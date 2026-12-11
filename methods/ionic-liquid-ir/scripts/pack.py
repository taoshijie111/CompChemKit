"""Build a neutral cubic Packmol box from two validated opls-ion-v1 documents."""

import argparse
import hashlib
import json
import math
from pathlib import Path
import shutil
import subprocess
import tempfile

import numpy as np


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def pack(cation, anion, output, units, executable, seed):
    paths = [cation, anion]
    models = [json.loads(p.read_text(encoding="utf-8")) for p in paths]
    charges = [m["formal_charge"] for m in models]
    if not (all(type(q) is int for q in charges) and charges[0] > 0 > charges[1] and units > 0):
        raise ValueError("Expected cation, anion and a positive number of formula units")
    divisor = math.gcd(*charges)
    counts = [abs(charges[1]) // divisor * units, charges[0] // divisor * units]
    mass = 0.0
    elements = []
    output.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory(dir=output) as scratch:
        work = Path(scratch)
        for i, (m, count) in enumerate(zip(models, counts)):
            atoms = m["atoms"]
            xyz = np.array(m["positions_nm"]) * 10
            if (
                m["schema"] != "opls-ion-v1"
                or m["mixing"] != "geometric"
                or xyz.shape != (len(atoms), 3)
                or not np.isfinite(xyz).all()
            ):
                raise ValueError("Invalid ion geometry or model")
            if abs(sum(a["charge"] for a in atoms) - charges[i]) > 1e-8:
                raise ValueError("Partial charges disagree with formal charge")
            mass += count * sum(a["mass"] for a in atoms)
            elements += [a["element"] for a in atoms] * count
            lines = [str(len(atoms)), "ion"]
            lines += [f"{a['element']} {x:.8f} {y:.8f} {z:.8f}" for a, (x, y, z) in zip(atoms, xyz)]
            (work / f"ion{i}.xyz").write_text("\n".join(lines) + "\n")
        for density, timeout in [(0.7, 300), (0.5, 300), (0.3, 600)]:
            length = max(3.0, (mass * 0.00166053906660 / density) ** (1 / 3))
            high = length * 10 - 1.1
            lines = ["tolerance 2.0", "filetype xyz", "output packed.xyz", f"seed {seed}", "nloop 200"]
            for i, n in enumerate(counts):
                lines += [
                    f"structure ion{i}.xyz",
                    f" number {n}",
                    f" inside box 1.1 1.1 1.1 {high:.8f} {high:.8f} {high:.8f}",
                    "end structure",
                ]
            packed = work / "packed.xyz"
            packed.unlink(missing_ok=True)
            deck = work / "pack.inp"
            deck.write_text("\n".join(lines) + "\n", encoding="ascii")
            with deck.open("rb") as inp, (output / f"pack_{density}.log").open("w") as log:
                try:
                    run = subprocess.run(
                        [executable],
                        stdin=inp,
                        cwd=work,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                        timeout=timeout,
                    )
                except subprocess.TimeoutExpired:
                    continue
            if (
                run.returncode == 0
                and packed.exists()
                and "Success!" in (output / f"pack_{density}.log").read_text(errors="replace")
            ):
                break
        else:
            raise RuntimeError("Packing budget exhausted. Inspect the packing logs.")
        lines = packed.read_text().splitlines()
        rows = [r.split() for r in lines[2:] if r.strip()]
        if int(lines[0]) != len(elements) or [r[0] for r in rows] != elements:
            raise ValueError("Packed atom count or element order differs from topology")
        xyz = np.array([[float(x) for x in r[1:4]] for r in rows]) / 10
        if xyz.shape != (len(elements), 3) or not (
            np.isfinite(xyz).all() and xyz.min() >= 0 and xyz.max() <= length
        ):
            raise ValueError("Invalid packed coordinates")
        np.savez_compressed(output / "box.npz", positions_nm=xyz, box_nm=length)
    components = []
    for role, path, n in zip(("cation", "anion"), paths, counts):
        p = output / (role + ".json")
        shutil.copyfile(path, p)
        components.append(dict(file=p.name, molecules=n, parameter_sha256=digest(p)))
    spec = dict(
        components=components,
        formula_units=units,
        cutoff_nm=1.0,
        packing_seed=seed,
        initial_density_g_cm3=mass * 0.00166053906660 / length**3,
        box_sha256=digest(output / "box.npz"),
    )
    (output / "model.json").write_text(json.dumps(spec, indent=2), encoding="utf8")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("cation", "anion", "output"):
        p.add_argument(name, type=Path)
    p.add_argument("--units", type=int, default=200)
    p.add_argument("--packmol", default="packmol")
    p.add_argument("--seed", type=int, default=17)
    a = p.parse_args()
    pack(a.cation, a.anion, a.output, a.units, a.packmol, a.seed)
