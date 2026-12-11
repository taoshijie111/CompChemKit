"""Run the fixed-charge liquid IR protocol for one neutral, packed composition."""

import argparse
import hashlib
import json
import math
import signal
import time
from pathlib import Path
import numpy as np
import openmm as mm
from openmm import unit
from filelock import FileLock
from pack import digest
from opls import create_system
from ir_signal import current_integrator, sample_batch, spectrum, half_distance

STOP = False


def read(p):
    return json.loads(Path(p).read_text())


def write(p, d):
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    q = p.with_suffix(p.suffix + ".tmp")
    q.write_text(json.dumps(d, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
    q.replace(p)


def stop_signal(signum, frame):
    global STOP
    STOP = True


def atomic_bytes(p, b):
    q = p.with_suffix(p.suffix + ".tmp")
    q.write_bytes(b)
    q.replace(p)


def atomic_npz(p, **arrays):
    import numpy as np

    q = p.with_suffix(p.suffix + ".tmp")
    with q.open("wb") as f:
        np.savez_compressed(f, **arrays)
    q.replace(p)


def protocol(temperature):
    if not (temperature is not None and 100 < float(temperature) < 1000):
        raise ValueError("Explicit production temperature required")
    return dict(
        schema="liquid-ir-fast-v2",
        temperature_K=float(temperature),
        pressure_bar=1.0,
        step_fs=0.5,
        sample_fs=1.0,
        initial_nvt_ps=100.0,
        npt_min_ps=2000.0,
        npt_max_ps=5000.0,
        npt_check_ps=1000.0,
        consecutive_passes=1,
        transition_ps=20.0,
        nve_block_ps=100.0,
        nve_max_ps=300.0,
        telemetry_ps=5.0,
        checkpoint_ps=25.0,
        correlation_ps=10.0,
        barostat_interval_steps=100,
        friction_ps_inverse=1.0,
        constraints=False,
        phase_verified=False,
        qc=dict(
            density_window_relative=0.02,
            density_cv=0.03,
            energy_window_kj_mol_atom=0.1,
            temperature_relative=0.03,
            rg_relative=0.05,
            rg_absolute_nm=0.01,
            coord_relative=0.1,
            coord_absolute=0.2,
            torsion_moment=0.1,
            msd_1ns_min_nm2=0.01,
            end_volume_relative=0.02,
            nve_slope_kj_mol_atom_ps=1e-4,
            nve_energy_range_kT=0.01,
            nve_temperature_relative=0.05,
            nve_temperature_shift_relative=0.02,
            block_spectral_L1=0.25,
        ),
        spectrum="Unbiased J dot J ACF; finite-record factor (N-lag)/N and Bartlett 10 ps lag window; classical relative PSD; no omega^2 or quantum correction",
        structural_sampling="First 16 whole ions per component: Rg, proper torsion moments, COM coordination within 0.7 nm, drift-corrected 1 ns COM MSD; engineering gates, not proof of phase or complete ergodicity",
    )


def worker(box, folder, platform_name, seed, resume, minimized=None):
    global STOP
    STOP = False
    cfg = protocol(300.0)
    spec = read(box / "model.json")
    if len(spec["components"]) != 2 or digest(box / "box.npz") != spec["box_sha256"]:
        raise ValueError("Expected a verified two-component box")
    models = []
    counts = []
    for component in spec["components"]:
        path = box / component["file"]
        if path.parent.resolve() != box.resolve() or digest(path) != component["parameter_sha256"]:
            raise ValueError("Ion parameter checksum or location differs from box manifest")
        models.append(read(path))
        counts.append(component["molecules"])
    if (
        models[0]["formal_charge"] <= 0
        or models[1]["formal_charge"] >= 0
        or any(type(n) is not int or n < 1 for n in counts)
        or sum(m["formal_charge"] * n for m, n in zip(models, counts)) != 0
    ):
        raise ValueError("Invalid salt stoichiometry")
    with np.load(box / "box.npz", allow_pickle=False) as data:
        _, system = create_system(models, counts, float(data["box_nm"]), spec["cutoff_nm"])
        xyz = data["positions_nm"]
    if xyz.shape != (system.getNumParticles(), 3) or not np.isfinite(xyz).all():
        raise ValueError("Invalid packed coordinates")
    positions = xyz * unit.nanometer
    cfg.update(
        seed=seed,
        minimized_sha256=digest(minimized) if minimized else None,
        box_manifest_sha256=digest(box / "model.json"),
        openmm=mm.__version__,
        numpy=np.__version__,
        code_sha256={
            name: digest(Path(__file__).with_name(name))
            for name in ["run_md.py", "opls.py", "ir_signal.py", "pack.py"]
        },
    )
    cfg["protocol_sha256"] = hashlib.sha256(json.dumps(cfg, sort_keys=True).encode()).hexdigest()
    cfgfile = folder / "protocol.json"
    if cfgfile.exists():
        if not resume:
            raise FileExistsError("Existing run. Use --resume, or choose a new output directory.")
        if read(cfgfile) != cfg:
            raise ValueError("Protocol, input, version or code changed. Use a new directory.")
    elif any(p.name != ".lock" for p in folder.iterdir()):
        raise FileExistsError("Refusing to overwrite an unrelated output directory")
    write(cfgfile, cfg)
    signal.signal(signal.SIGTERM, stop_signal)
    signal.signal(signal.SIGINT, stop_signal)
    checkpoint = folder / "checkpoint"
    checkpoint.mkdir(exist_ok=True)
    initial_status = read(folder / "status.json") if (folder / "status.json").exists() else {}
    if initial_status.get("status") in [
        "complete",
        "equilibration_unresolved",
        "numerical_failed",
        "spectrum_unstable",
    ]:
        return
    ctx = None
    it = None
    pg = {}
    rows = []
    tracker = {}
    slot = "b"

    def status(value, **extra):
        write(
            folder / "status.json",
            dict(
                status=value,
                phase=pg.get("phase", "initialization"),
                phase_ps=pg.get("elapsed", 0),
                phase_verified=False,
                **extra,
            ),
        )

    try:
        n = system.getNumParticles()
        masses = np.array([system.getParticleMass(i).value_in_unit(unit.dalton) for i in range(n)])
        nb = next(f for f in system.getForces() if isinstance(f, mm.NonbondedForce))
        charges = np.array(
            [nb.getParticleParameters(i)[0].value_in_unit(unit.elementary_charge) for i in range(n)]
        )
        if not (abs(charges.sum()) < 1e-05 and system.getNumConstraints() == 0 and np.all(masses > 0)):
            raise ValueError(
                "Failed check: abs(charges.sum()) < 1e-05 and system.getNumConstraints() == 0 and np.all(masses > 0)"
            )
        R = 0.00831446261815324
        T = cfg["temperature_K"]
        mass_total = masses.sum()
        barostat = mm.MonteCarloBarostat(cfg["pressure_bar"] * unit.bar, T * unit.kelvin, 0)
        barostat.setRandomNumberSeed(seed + 1)
        system.addForce(barostat)
        tracked = []
        group_indices = []
        torsions = []
        offset = 0
        for component, model in zip(spec["components"], models):
            size = len(model["atoms"])
            indices = []
            bonds = {tuple(sorted(b[:2])) for b in model["bonds"]}
            proper = [
                r[:4]
                for r in model["torsions"] + model.get("rb_torsions", [])
                if len(set(r[:4])) == 4 and all(tuple(sorted(r[k : k + 2])) in bonds for k in range(3))
            ][:8]
            for i in range(component["molecules"]):
                if i < 16:
                    indices.append(len(tracked))
                    tracked.append(np.arange(offset, offset + size))
                    torsions.extend([[offset + j for j in q] for q in proper])
                offset += size
            group_indices.append(indices)
        tracked_masses = [masses[a] for a in tracked]
        torsions = np.array(torsions, dtype=int)

        def context_for(phase, dt=0.5):
            barostat.setFrequency(cfg["barostat_interval_steps"] if phase == "npt" else 0)
            if phase in ["nve", "nve_transition"]:
                newit = current_integrator(charges, dt, cfg["sample_fs"])
            else:
                newit = mm.LangevinMiddleIntegrator(
                    T * unit.kelvin,
                    cfg["friction_ps_inverse"] / unit.picosecond,
                    cfg["step_fs"] * unit.femtosecond,
                )
                newit.setRandomNumberSeed(seed + pg.get("restarts", 0) + 17 + pg.get("block", 0))
            platform = mm.Platform.getPlatformByName(platform_name) if platform_name else None
            props = (
                {"Precision": "mixed", "DeterministicForces": "true"}
                if platform and platform.getName() == "CUDA"
                else {}
            )
            newctx = mm.Context(system, newit, platform, props) if platform else mm.Context(system, newit)
            write(
                folder / "runtime.json",
                dict(platform=newctx.getPlatform().getName(), openmm=mm.__version__, numpy=np.__version__),
            )
            return newctx, newit

        def portable():
            return ctx.getState(getPositions=True, getVelocities=True, getParameters=True)

        def save():
            nonlocal slot
            slot = "a" if slot == "b" else "b"
            dest = checkpoint / slot
            dest.mkdir(exist_ok=True)
            atomic_bytes(dest / "checkpoint.bin", ctx.createCheckpoint())
            atomic_bytes(dest / "state.xml", mm.XmlSerializer.serialize(portable()).encode())
            if tracker:
                with (dest / "structure.npz").open("wb") as f:
                    np.savez_compressed(f, **tracker)
            pg["metric_count"] = len(rows)
            pg["protocol_sha256"] = cfg["protocol_sha256"]
            write(dest / "progress.json", pg)
            write(checkpoint / "current.json", {"slot": slot})
            status("running")

        def transition(phase, block=0, dt=0.5, source_xml=None):
            nonlocal ctx, it, pg, tracker
            previous = pg.get("phase")
            state = mm.XmlSerializer.deserialize(Path(source_xml).read_text()) if source_xml else portable()
            del ctx, it
            ctx, it = context_for(phase, dt)
            ctx.setState(state)
            v = np.asarray(state.getVelocities(asNumpy=True).value_in_unit(unit.nanometer / unit.picosecond))
            if not source_xml and (previous in ["nve", "nve_transition"]) != (
                phase in ["nve", "nve_transition"]
            ):
                force = (
                    ctx.getState(getForces=True)
                    .getForces(asNumpy=True)
                    .value_in_unit(unit.kilojoule_per_mole / unit.nanometer)
                )
                v += (
                    ((1 if phase in ["nve", "nve_transition"] else -1) * 0.5 * cfg["step_fs"] * 0.001)
                    * force
                    / masses[:, None]
                )
            ctx.setVelocities(v * unit.nanometer / unit.picosecond)
            pg.update(
                phase=phase,
                elapsed=0.0,
                block=block,
                dt_fs=dt,
                samples=0,
                attempt=0 if dt == 0.5 else 1,
                target_ps=cfg["nve_block_ps"],
            )
            if phase == "npt":
                tracker = {}
                pg["consecutive_passes"] = 0
            if phase == "nve_transition":
                dest = folder / "blocks" / "00"
                dest.mkdir(parents=True, exist_ok=True)
                if not source_xml:
                    atomic_bytes(dest / "start.xml", mm.XmlSerializer.serialize(portable()).encode())
                record()
            save()

        def record(structure=False):
            state = ctx.getState(getEnergy=True, getPositions=True, getVelocities=True, getForces=True)
            for arr in [
                state.getPositions(asNumpy=True),
                state.getVelocities(asNumpy=True),
                state.getForces(asNumpy=True),
            ]:
                if not (np.isfinite(arr._value).all()):
                    raise ValueError("Nonfinite coordinates/velocities/forces")
            ep = state.getPotentialEnergy().value_in_unit(unit.kilojoule_per_mole)
            ek = state.getKineticEnergy().value_in_unit(unit.kilojoule_per_mole)
            box = np.asarray(state.getPeriodicBoxVectors(asNumpy=True).value_in_unit(unit.nanometer))
            length = float(box[0, 0])
            vol = float(np.linalg.det(box))
            if not (np.allclose(box, np.eye(3) * length, atol=1e-07) and length > 2 * spec["cutoff_nm"]):
                raise ValueError(
                    "Failed check: np.allclose(box, np.eye(3) * length, atol=1e-07) and length > 2 * spec['cutoff_nm']"
                )
            temp = 2 * ek / ((3 * n) * R)
            row = dict(
                phase=pg["phase"],
                block=pg.get("block", 0),
                attempt=pg.get("attempt", 0),
                wall_unix=time.time(),
                ps=pg["elapsed"],
                temperature_K=float(temp),
                density=mass_total * 0.00166053906660 / vol,
                volume_nm3=vol,
                potential_per_atom=ep / n,
                total_per_atom=(ep + ek) / n,
            )
            if not (
                all(
                    (
                        math.isfinite(row[k])
                        for k in ["temperature_K", "density", "potential_per_atom", "total_per_atom"]
                    )
                )
            ):
                raise ValueError(
                    "Failed check: all((math.isfinite(row[k]) for k in ['temperature_K', 'density', 'potential_per_atom', 'total_per_atom']))"
                )
            if not (0.2 * T < temp < 2 * T and 0.05 < row["density"] < 5 and (abs(ep / n) < 1000000.0)):
                raise ValueError("trajectory_unstable")
            if structure:
                pos = np.asarray(state.getPositions(asNumpy=True).value_in_unit(unit.nanometer))
                centres = []
                rg = []
                for ix, ma in zip(tracked, tracked_masses):
                    p = pos[ix]
                    c = np.sum(p * ma[:, None], axis=0) / ma.sum()
                    centres.append(c)
                    rg.append(np.sqrt(np.sum(ma * np.sum((p - c) ** 2, axis=1)) / ma.sum()))
                centres = np.asarray(centres)
                frac = centres / length
                if tracker:
                    delta = frac - tracker["last_frac"]
                    delta -= np.rint(delta)
                    unwrapped = tracker["last_unwrapped"] + delta * length
                    times = np.append(tracker["times"], pg["elapsed"])[-202:]
                    history = np.concatenate([tracker["history"], unwrapped[None]])[-202:]
                else:
                    unwrapped = centres.copy()
                    times = np.array([pg["elapsed"]])
                    history = unwrapped[None]
                tracker.update(last_frac=frac, last_unwrapped=unwrapped, times=times, history=history)
                row["rg"] = [float(np.mean(np.array(rg)[g])) for g in group_indices]
                if len(torsions):
                    a, b, c, d = np.moveaxis(pos[torsions], 1, 0)
                    b0 = a - b
                    b1 = c - b
                    b2 = d - c
                    b1 /= np.linalg.norm(b1, axis=1)[:, None]
                    v = b0 - (b0 * b1).sum(axis=1)[:, None] * b1
                    w = b2 - (b2 * b1).sum(axis=1)[:, None] * b1
                    denom = np.linalg.norm(v, axis=1) * np.linalg.norm(w, axis=1)
                    valid = denom > 1e-8
                    cos = (v[valid] * w[valid]).sum(axis=1) / denom[valid]
                    sin = (np.cross(b1[valid], v[valid]) * w[valid]).sum(axis=1) / denom[valid]
                    row["torsion"] = [float(cos.mean()), float(sin.mean())] if valid.any() else [0.0, 0.0]
                else:
                    row["torsion"] = [0.0, 0.0]
                if len(group_indices) > 1:
                    delta = centres[group_indices[0]][:, None, :] - centres[group_indices[1]][None, :, :]
                    delta -= np.rint(delta / length) * length
                    row["coordination"] = float(np.mean(np.sum(np.sum(delta**2, axis=2) < 0.7**2, axis=1)))
                else:
                    row["coordination"] = 0.0
                anchor = np.argmin(abs(times - (pg["elapsed"] - 1000.0)))
                if pg["elapsed"] - times[anchor] >= 995:
                    displacement = unwrapped - history[anchor]
                    displacement -= displacement.mean(axis=0)
                    row["msd_1ns"] = [
                        float(np.mean(np.sum(displacement[g] ** 2, axis=1))) for g in group_indices
                    ]
                else:
                    row["msd_1ns"] = None
            rows.append(row)
            with (folder / "metrics.jsonl").open("a") as f:
                f.write(json.dumps(row, allow_nan=False) + "\n")
            return row

        def equilibrium_check():
            tail = [r for r in rows if r["phase"] == "npt" and r["ps"] > pg["elapsed"] - 1000]
            left = [r for r in tail if r["ps"] <= pg["elapsed"] - 500]
            right = [r for r in tail if r["ps"] > pg["elapsed"] - 500]
            q = cfg["qc"]
            checks = {}
            values = {}
            if len(left) < 95 or len(right) < 95:
                return {"pass": False, "reason": "insufficient_history"}

            def means(key):
                return np.mean([r[key] for r in left], axis=0), np.mean([r[key] for r in right], axis=0)

            a, b = means("density")
            values["density_relative_shift"] = float(abs(a - b) / b)
            checks["density"] = abs(a - b) / b < q["density_window_relative"]
            values["density_cv"] = float(np.std([r["density"] for r in right]) / b)
            checks["density_variation"] = values["density_cv"] < q["density_cv"]
            a, b = means("potential_per_atom")
            values["energy_shift"] = float(abs(a - b))
            checks["energy"] = abs(a - b) < q["energy_window_kj_mol_atom"]
            a, b = means("temperature_K")
            checks["temperature"] = (
                abs(b - T) / T < q["temperature_relative"] and abs(a - b) / T < q["temperature_relative"]
            )
            a, b = means("rg")
            checks["rg"] = bool(np.all(abs(a - b) < q["rg_absolute_nm"] + q["rg_relative"] * abs(b)))
            a, b = means("torsion")
            checks["torsion"] = bool(np.all(abs(a - b) < q["torsion_moment"]))
            a, b = means("coordination")
            checks["coordination"] = abs(a - b) < q["coord_absolute"] + q["coord_relative"] * abs(b)
            values["msd_1ns"] = right[-1]["msd_1ns"]
            values["low_mobility"] = (
                values["msd_1ns"] is not None and min(values["msd_1ns"]) < q["msd_1ns_min_nm2"]
            )
            values["end_volume_relative"] = float(
                abs(right[-1]["volume_nm3"] / np.mean([r["volume_nm3"] for r in right]) - 1)
            )
            return dict(
                pass_all=all(checks.values()),
                checks={k: bool(v) for k, v in checks.items()},
                values=values,
                ps=pg["elapsed"],
                phase_verified=False,
            )

        if (checkpoint / "current.json").exists():
            slot = read(checkpoint / "current.json")["slot"]
            dest = checkpoint / slot
            pg = read(dest / "progress.json")
            if not (pg["protocol_sha256"] == cfg["protocol_sha256"]):
                raise ValueError("Failed check: pg['protocol_sha256'] == cfg['protocol_sha256']")
            pg["restarts"] = pg.get("restarts", 0) + 1
            ctx, it = context_for(pg["phase"], pg.get("dt_fs", 0.5))
            try:
                ctx.loadCheckpoint((dest / "checkpoint.bin").read_bytes())
                restart = "binary_exact"
            except Exception:
                ctx.setState(mm.XmlSerializer.deserialize((dest / "state.xml").read_text()))
                restart = "portable_state_rng_reinitialized"
            if (dest / "structure.npz").exists():
                tracker = dict(np.load(dest / "structure.npz"))
            if pg["metric_count"]:
                lines = (folder / "metrics.jsonl").read_text().splitlines()[: pg["metric_count"]]
                if len(lines) != pg["metric_count"]:
                    raise OSError("Checkpoint telemetry is incomplete")
                rows = [json.loads(line) for line in lines]
            (folder / "metrics.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
            with (folder / "restarts.jsonl").open("a") as f:
                f.write(
                    json.dumps(
                        {"unix": time.time(), "kind": restart, "phase": pg["phase"], "ps": pg["elapsed"]}
                    )
                    + "\n"
                )
        else:
            pg = dict(phase="initial_nvt", elapsed=0.0, block=0, restarts=0, dt_fs=0.5, samples=0, attempt=0)
            status("running")
            ctx, it = context_for("initial_nvt")
            ctx.setPositions(positions)
            if minimized is None:
                mm.LocalEnergyMinimizer.minimize(ctx, 10, 5000)
            else:
                with np.load(minimized, allow_pickle=False) as cache:
                    coords = cache["positions_nm"]
                    if (
                        str(cache["model_sha256"].item()) != cfg["box_manifest_sha256"]
                        or coords.shape != xyz.shape
                        or not np.isfinite(coords).all()
                    ):
                        raise ValueError("Cached minimization does not match this box")
                    ctx.setPositions(coords * unit.nanometer)

            def minimum_force_rms():
                f = (
                    ctx.getState(getForces=True)
                    .getForces(asNumpy=True)
                    .value_in_unit(unit.kilojoule_per_mole / unit.nanometer)
                )
                if not (np.isfinite(f).all()):
                    raise ValueError("Nonfinite minimized force")
                return float(np.sqrt(np.mean(np.sum(f * f, axis=1))))

            rms = minimum_force_rms()
            extra = 0
            if rms > 10.1:
                mm.LocalEnergyMinimizer.minimize(ctx, 10, 20000)
                extra = 20000
                rms = minimum_force_rms()
            write(
                folder / "minimization_qc.json",
                dict(
                    force_vector_rms_kj_mol_nm=rms,
                    threshold=10.1,
                    extra_iteration_budget=extra,
                    pass_all=rms <= 10.1,
                ),
            )
            if not (rms <= 10.1):
                raise ValueError("Minimization did not converge within the bounded budget")
            ctx.setVelocitiesToTemperature(T, seed)
            save()
        while not STOP:
            phase = pg["phase"]
            if phase in ["initial_nvt", "npt"]:
                if (
                    phase == "npt"
                    and pg["elapsed"] >= cfg["npt_min_ps"]
                    and pg["elapsed"] % cfg["npt_check_ps"] == 0
                ):
                    qc = equilibrium_check()
                    write(folder / "equilibration_qc.json", qc)
                    if qc.get("pass_all"):
                        transition("nve_transition")
                        continue
                    if pg["elapsed"] >= cfg["npt_max_ps"]:
                        save()
                        status(
                            "equilibration_unresolved",
                            reason="NPT budget reached with unresolved stability checks",
                        )
                        return
                limit = (
                    cfg["initial_nvt_ps"]
                    if phase == "initial_nvt"
                    else min(
                        cfg["npt_max_ps"],
                        max(cfg["npt_min_ps"], (math.floor(pg["elapsed"] / 1000) + 1) * 1000),
                    )
                )
                while pg["elapsed"] < limit - 1e-8 and not STOP:
                    duration = min(cfg["telemetry_ps"], limit - pg["elapsed"])
                    steps = round(duration / (cfg["step_fs"] * 0.001))
                    it.step(steps)
                    pg["elapsed"] = round(pg["elapsed"] + duration, 9)
                    record(phase == "npt")
                    if (
                        abs(
                            pg["elapsed"] / cfg["checkpoint_ps"] - round(pg["elapsed"] / cfg["checkpoint_ps"])
                        )
                        < 1e-8
                    ):
                        save()
                if STOP:
                    break
                if phase == "initial_nvt":
                    transition("npt")
            elif phase == "nve_transition":
                while pg["elapsed"] < cfg["transition_ps"] - 1e-8 and not STOP:
                    count = min(
                        n, 5000, round((cfg["transition_ps"] - pg["elapsed"]) / (cfg["sample_fs"] * 0.001))
                    )
                    sample_batch(it, count)
                    pg["elapsed"] = round(pg["elapsed"] + count * cfg["sample_fs"] * 0.001, 9)
                    record()
                    save()
                if STOP:
                    break
                # Keep the same context, full-step velocities and integrator. No rescaling or thermostat.
                pg.update(phase="nve", elapsed=0.0, samples=0, target_ps=cfg["nve_block_ps"])
                record()
                save()
            elif phase == "nve":
                dest = folder / "blocks" / "00"
                dest.mkdir(parents=True, exist_ok=True)
                maximum = round(cfg["nve_max_ps"] / (cfg["sample_fs"] * 0.001))
                file = dest / f"current_attempt{pg['attempt']}.npy"
                if pg["samples"] and not file.exists():
                    raise OSError("Missing checkpointed current data")
                data = np.lib.format.open_memmap(
                    file, mode="r+" if file.exists() else "w+", dtype="float64", shape=(maximum, 3)
                )
                target = round(pg["target_ps"] / (cfg["sample_fs"] * 0.001))
                while pg["samples"] < target and not STOP:
                    count = min(n, 5000, target - pg["samples"])
                    j = sample_batch(it, count)
                    a = pg["samples"]
                    data[a : a + count] = j
                    data.flush()
                    pg["samples"] += count
                    pg["elapsed"] = pg["samples"] * cfg["sample_fs"] * 0.001
                    record()
                    save()
                if STOP:
                    del data
                    break
                current = np.array(data[: pg["samples"]])
                del data
                q = cfg["qc"]
                numchecks = []
                for part in ["nve_transition", "nve"]:
                    rr = [r for r in rows if r["phase"] == part and r["attempt"] == pg["attempt"]]
                    tt = np.array([r["ps"] for r in rr])
                    ee = np.array([r["total_per_atom"] for r in rr])
                    temp = np.array([r["temperature_K"] for r in rr])
                    slope = float(np.polyfit(tt, ee, 1)[0])
                    spread = float(np.ptp(ee))
                    edge = min(5, max(1, len(temp) // 2))
                    valid = (
                        abs(slope) < q["nve_slope_kj_mol_atom_ps"]
                        and spread < q["nve_energy_range_kT"] * 1.5 * R * T
                        and abs(temp.mean() / T - 1) < q["nve_temperature_relative"]
                        and abs(temp[-edge:].mean() - temp[:edge].mean()) / T
                        < q["nve_temperature_shift_relative"]
                    )
                    numchecks.append(
                        dict(
                            phase=part,
                            pass_all=bool(valid),
                            energy_slope_kj_mol_atom_ps=slope,
                            energy_range_kj_mol_atom=spread,
                            mean_temperature_K=float(temp.mean()),
                        )
                    )
                valid = all(x["pass_all"] for x in numchecks)
                qc = dict(
                    pass_all=valid,
                    step_fs=pg["dt_fs"],
                    sample_fs=cfg["sample_fs"],
                    checks=numchecks,
                    attempt=pg["attempt"],
                    barostat_frequency=0,
                    thermostat=False,
                )
                write(dest / f"numerical_{pg['target_ps']:g}ps_attempt{pg['attempt']}.json", qc)
                if not valid:
                    atomic_npz(dest / f"failed_current_attempt{pg['attempt']}.npz", current=current)
                    if pg["attempt"] == 0:
                        transition("nve_transition", 0, 0.25, dest / "start.xml")
                        continue
                    status("numerical_failed", reason="NVE checks failed at 0.5 and 0.25 fs")
                    return
                distance, halves = half_distance(current, cfg["sample_fs"], cfg["correlation_ps"])
                stable = distance <= q["block_spectral_L1"]
                sq = dict(
                    pass_all=stable,
                    L1=distance,
                    threshold=q["block_spectral_L1"],
                    definition="integral_400_4000 abs(area_normalized_first_half - area_normalized_second_half) d_wavenumber",
                    sample_ps=pg["target_ps"],
                    half_ps=pg["target_ps"] / 2,
                    meaning="Within-trajectory stability screening, not independent replication",
                    phase_verified=False,
                )
                write(dest / f"spectrum_{pg['target_ps']:g}ps.json", sq)
                if not stable and pg["target_ps"] < cfg["nve_max_ps"]:
                    pg["target_ps"] += cfg["nve_block_ps"]
                    save()
                    continue
                atomic_npz(
                    folder / "current.npz",
                    current=current,
                    sample_fs=cfg["sample_fs"],
                    discarded_transition_ps=cfg["transition_ps"],
                )
                atomic_npz(
                    folder / "spectrum.npz", **spectrum(current, cfg["sample_fs"], cfg["correlation_ps"])
                )
                atomic_npz(folder / "half_spectra.npz", **halves)
                write(folder / "numerical_qc.json", qc)
                write(folder / "spectrum_qc.json", sq)
                status(
                    "complete" if stable else "spectrum_unstable",
                    production_ps=pg["target_ps"],
                    npt_qc_passed=True,
                )
                return
            else:
                raise ValueError("Unknown phase " + phase)
        save()
        status("interrupted", reason="Graceful checkpoint; safe to resume")
        raise SystemExit(75)
    except (FloatingPointError, ValueError) as exc:
        status("numerical_failed", reason=str(exc))
        raise
    except mm.OpenMMException as exc:
        numerical = any(s in str(exc).lower() for s in ("nan", "infinite", "nonfinite"))
        status("numerical_failed" if numerical else "interrupted", reason=str(exc))
        raise


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("box", type=Path)
    p.add_argument("out", type=Path)
    p.add_argument("--platform", default="CPU", help="OpenMM platform, e.g. CUDA, CPU or Reference")
    p.add_argument("--seed", type=int, default=17)
    p.add_argument("--resume", action="store_true")
    p.add_argument(
        "--minimized", type=Path, help="Optional positions_nm plus model_sha256 of this box manifest"
    )
    a = p.parse_args()
    if not 0 < a.seed < 2**31 - 10000:
        p.error("Choose a positive OpenMM seed below 2^31-10000")
    a.out.mkdir(parents=True, exist_ok=True)
    with FileLock(str(a.out / ".lock"), timeout=0):
        worker(a.box, a.out, a.platform, a.seed, a.resume, a.minimized)
