"""Convert a matched CL&P template or a LigParGen 3 OpenMM helper to one audited ion."""

import argparse
import contextlib
import importlib.util
import io
import json
import math
import os
from pathlib import Path
import networkx as nx
import numpy as np
import openmm as mm
from openmm import unit
from rdkit import Chem
from opls import create_system, energy, exceptions_from_bonds
from pack import digest


def module(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def skeleton(elements, bonds):
    g = nx.Graph()
    for i, e in enumerate(elements):
        g.add_node(i, element=e)
    g.add_edges_from((int(b[0]), int(b[1])) for b in bonds)
    return g


def clp_parameters(ion, source, parser):
    ff = module(parser, "fftool_model")
    source = source.resolve()
    out = io.StringIO()
    cwd = Path.cwd()
    try:
        os.chdir(source.parent)
        with contextlib.redirect_stdout(out):
            mol = ff.mol(str(source))
    finally:
        os.chdir(cwd)

    if any(x in out.getvalue().lower() for x in ["missing force field", "error", " removed", "duplicate"]):
        raise ValueError("Incomplete CL&P template: " + out.getvalue()[-400:])
    d = {
        "schema": "opls-ion-v1",
        "ion_id": ion["ion_id"],
        "source": "CL&P",
        "mixing": "geometric",
        "atoms": [],
        "bonds": [],
        "angles": [],
        "torsions": [],
        "rb_torsions": [],
    }
    for a in mol.atom:
        if not (a.pot == "lj" and len(a.par) == 2):
            raise ValueError("Failed check: a.pot == 'lj' and len(a.par) == 2")
        d["atoms"].append(
            dict(
                element=ff.atomic_symbol(a.name),
                name=a.uname,
                mass=a.m,
                charge=a.q,
                sigma_nm=a.par[0] / 10,
                epsilon_kj=a.par[1],
                source_type=a.name,
            )
        )
    for b in mol.bond:
        if not (b.pot == "harm" and len(b.par) == 2):
            raise ValueError("rigid_or_missing_bond")
        d["bonds"].append([b.i, b.j, b.par[0] / 10, b.par[1] * 100])
    for a in mol.angle:
        if not (a.pot == "harm" and len(a.par) == 2):
            raise ValueError("rigid_or_missing_angle")
        d["angles"].append([a.i, a.j, a.k, math.radians(a.par[0]), a.par[1]])
    for t in mol.dihed + mol.dimpr:
        if not (t.pot in ["opls", "cos3", "cos4"] and len(t.par) in [3, 4]):
            raise ValueError(("unsupported_torsion", t.pot))
        for n, k in enumerate(t.par, 1):
            if k:
                d["torsions"].append([t.i, t.j, t.k, t.l, n, 0 if n % 2 else math.pi, k / 2])
    d["positions_nm"] = [[a.x / 10, a.y / 10, a.z / 10] for a in mol.atom]
    d["exceptions"] = exceptions_from_bonds(d["atoms"], d["bonds"])
    d["provenance"] = {
        "template": source.name,
        "template_sha256": digest(source),
        "ff_sha256": digest(source.parent / mol.ffile),
        "parser_sha256": digest(parser),
        "charge_model": "published_CL&P",
    }
    return d, None


def lpg_parameters(ion, helper):
    generated = module(helper, "ion_openmm")
    pdb, system = generated.build(constraints=None, rigidWater=False, removeCMMotion=False)
    if not (system.getNumConstraints() == 0):
        raise ValueError("Failed check: system.getNumConstraints() == 0")
    atoms = list(pdb.topology.atoms())
    d = {
        "schema": "opls-ion-v1",
        "ion_id": ion["ion_id"],
        "source": "LigParGen-3.0.1",
        "mixing": "geometric",
        "atoms": [],
        "bonds": [],
        "angles": [],
        "torsions": [],
        "rb_torsions": [],
        "exceptions": [],
    }
    for i, (q, s, e) in enumerate(generated.ATOMS):
        d["atoms"].append(
            dict(
                element=atoms[i].element.symbol,
                name=atoms[i].name,
                mass=system.getParticleMass(i).value_in_unit(unit.dalton),
                charge=q,
                sigma_nm=s,
                epsilon_kj=e,
            )
        )
    for f in system.getForces():
        if isinstance(f, mm.HarmonicBondForce):
            for i in range(f.getNumBonds()):
                a, b, r, k = f.getBondParameters(i)
                d["bonds"].append(
                    [
                        a,
                        b,
                        r.value_in_unit(unit.nanometer),
                        k.value_in_unit(unit.kilojoule_per_mole / unit.nanometer**2),
                    ]
                )
        elif isinstance(f, mm.HarmonicAngleForce):
            for i in range(f.getNumAngles()):
                a, b, c, t, k = f.getAngleParameters(i)
                d["angles"].append(
                    [
                        a,
                        b,
                        c,
                        t.value_in_unit(unit.radian),
                        k.value_in_unit(unit.kilojoule_per_mole / unit.radian**2),
                    ]
                )
        elif isinstance(f, mm.PeriodicTorsionForce):
            for i in range(f.getNumTorsions()):
                a, b, c, e, n, p, k = f.getTorsionParameters(i)
                d["torsions"].append(
                    [a, b, c, e, n, p.value_in_unit(unit.radian), k.value_in_unit(unit.kilojoule_per_mole)]
                )
        elif isinstance(f, mm.RBTorsionForce):
            for i in range(f.getNumTorsions()):
                row = f.getTorsionParameters(i)
                d["rb_torsions"].append(
                    list(row[:4]) + [x.value_in_unit(unit.kilojoule_per_mole) for x in row[4:]]
                )
        elif isinstance(f, mm.NonbondedForce):
            for i in range(f.getNumExceptions()):
                a, b, q, s, e = f.getExceptionParameters(i)
                d["exceptions"].append(
                    [
                        a,
                        b,
                        q.value_in_unit(unit.elementary_charge**2),
                        s.value_in_unit(unit.nanometer),
                        e.value_in_unit(unit.kilojoule_per_mole),
                    ]
                )
        elif isinstance(f, mm.CustomNonbondedForce):
            if not ("sqrt(sigma1*sigma2)" in f.getEnergyFunction() and f.getNumPerParticleParameters() == 2):
                raise ValueError("unexpected_lj_function")
        else:
            raise ValueError("unsupported_force_" + type(f).__name__)
    d["positions_nm"] = np.asarray(pdb.positions.value_in_unit(unit.nanometer)).tolist()
    d["provenance"] = {
        "source_files": {
            p.name: digest(p)
            for p in helper.parent.glob(helper.stem.rsplit(".", 1)[0] + ".openmm.*")
            if p.is_file()
        },
        "charge_model": "unscaled_CM1A",
    }
    return d, system


def validate(d, ion, mh, native_system=None):
    atoms = d["atoms"]
    n = len(atoms)
    if not (len(d["positions_nm"]) == n):
        raise ValueError("Failed check: len(d['positions_nm']) == n")
    for a in atoms:
        if not (all((math.isfinite(a[k]) for k in ["mass", "charge", "sigma_nm", "epsilon_kj"]))):
            raise ValueError(
                "Failed check: all((math.isfinite(a[k]) for k in ['mass', 'charge', 'sigma_nm', 'epsilon_kj']))"
            )
        if not (a["mass"] > 0 and a["sigma_nm"] >= 0 and (a["epsilon_kj"] >= 0)):
            raise ValueError("Failed check: a['mass'] > 0 and a['sigma_nm'] >= 0 and (a['epsilon_kj'] >= 0)")
        if not (a["epsilon_kj"] == 0 or a["sigma_nm"] > 0):
            raise ValueError("Failed check: a['epsilon_kj'] == 0 or a['sigma_nm'] > 0")
    for row in d["bonds"]:
        if not (row[2] > 0 and row[3] > 0):
            raise ValueError("zero_or_missing_bond")
    for row in d["angles"]:
        if not (0 < row[3] <= math.pi + 1e-05 and row[4] > 0):
            raise ValueError("zero_or_missing_angle")
    g = skeleton([a["element"] for a in atoms], d["bonds"])
    expected = skeleton(
        [a.GetSymbol() for a in mh.GetAtoms()],
        [(b.GetBeginAtomIdx(), b.GetEndAtomIdx()) for b in mh.GetBonds()],
    )
    gm = nx.algorithms.isomorphism.GraphMatcher(expected, g, node_match=lambda a, b: a == b)
    if not (gm.is_isomorphic()):
        raise ValueError("atom_or_connectivity_mismatch")
    d["input_to_parameter_atom"] = {str(i): j for i, j in gm.mapping.items()}
    expected_angles = {tuple(sorted((i, k))) + (j,) for j in g for i in g[j] for k in g[j] if i < k}
    got_angles = {tuple(sorted((int(a[0]), int(a[2])))) + (int(a[1]),) for a in d["angles"]}
    if not (expected_angles == got_angles):
        raise ValueError("missing_or_extra_angle")
    if not (len(d["bonds"]) == len(set((tuple(sorted(b[:2])) for b in d["bonds"])))):
        raise ValueError("duplicate_bond")
    ref_ex = exceptions_from_bonds(atoms, d["bonds"])
    actual = {tuple(sorted(x[:2])): x for x in d["exceptions"]}
    expected_ex = {tuple(sorted(x[:2])): x for x in ref_ex}
    if not (actual.keys() == expected_ex.keys()):
        raise ValueError("exception_pair_mismatch")
    for pair, row in expected_ex.items():
        a = actual[pair]
        if not (abs(a[2] - row[2]) < 1e-08 and abs(a[4] - row[4]) < 1e-08):
            raise ValueError("exception_scaling_mismatch")
        if row[4] > 0:
            if not (abs(a[3] - row[3]) < 1e-08):
                raise ValueError("exception_mixing_mismatch")
    _, system = create_system([d])
    e = energy(system, d["positions_nm"])
    result = {"finite_energy_kj_mol": e, "constraints": 0, "complete_bonds_angles": True}
    if native_system is not None:
        # A numerical translation check, not a new QM/method benchmark.
        displaced = np.array(d["positions_nm"]) + np.random.default_rng(17).normal(0, 0.0003, (n, 3))
        delta = abs(energy(system, displaced) - energy(native_system, displaced))
        if not (delta < 1e-05):
            raise ValueError("native_translation_energy_mismatch_" + str(delta))
        result["native_translation_abs_error_kj_mol"] = delta
    total = sum(a["charge"] for a in atoms)
    delta = int(ion["charge"]) - total
    allowed = max(1e-5, n * 0.500001e-6) if d["source"].startswith("LigParGen") else 1e-5
    if not (abs(delta) <= allowed):
        raise ValueError("net_charge_mismatch_" + str(total))
    if delta:
        index = max(range(n), key=lambda i: abs(atoms[i]["charge"]))
        atoms[index]["charge"] += delta
        d["exceptions"] = exceptions_from_bonds(atoms, d["bonds"])
        result["charge_rounding_correction"] = {"atom": index, "delta_e": delta, "original_total_e": total}
    if not (abs(sum((a["charge"] for a in atoms)) - int(ion["charge"])) < 1e-10):
        raise ValueError("Failed check: abs(sum((a['charge'] for a in atoms)) - int(ion['charge'])) < 1e-10")
    return result


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "sdf",
        type=Path,
        help="Single ion SDF with explicit hydrogens, correct bond orders, charge and stereochemistry",
    )
    p.add_argument("output", type=Path)
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--clp", type=Path, help="Matched CL&P template, next to its force-field file")
    src.add_argument("--ligpargen", type=Path, help="Generated ion.openmm.py, next to its XML and PDB")
    p.add_argument("--fftool", type=Path, help="fftool.py used to read CL&P")
    args = p.parse_args()
    mh = Chem.MolFromMolFile(str(args.sdf), removeHs=False)
    if mh is None or len(Chem.GetMolFrags(mh)) != 1 or Chem.AddHs(mh).GetNumAtoms() != mh.GetNumAtoms():
        raise ValueError("Expected one explicit-H ion")
    charge = Chem.GetFormalCharge(mh)
    if (
        not charge
        or any(a.GetNumRadicalElectrons() for a in mh.GetAtoms())
        or any(str(s.specified) == "Unspecified" for s in Chem.FindPotentialStereo(mh))
    ):
        raise ValueError("Resolve charge, radicals and stereochemistry before parameterization")
    ion = dict(ion_id=args.sdf.stem, charge=charge)
    if args.clp and not args.fftool:
        p.error("--clp requires --fftool")
    d, native = (
        clp_parameters(ion, args.clp, args.fftool) if args.clp else lpg_parameters(ion, args.ligpargen)
    )
    d["quality"] = validate(d, ion, mh, native)
    d.update(formal_charge=charge, smiles=Chem.MolToSmiles(Chem.RemoveHs(mh)), input_sha256=digest(args.sdf))
    with args.output.open("x", encoding="utf8") as f:
        json.dump(d, f, indent=2, allow_nan=False)
