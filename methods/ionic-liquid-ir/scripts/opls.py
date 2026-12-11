"""Portable fixed-charge OPLS model loader. Builds systems; never starts MD."""

import math
import numpy as np
import openmm as mm
from openmm import app, unit

LJ_EXPR = "4*epsilon*((sigma/r)^12-(sigma/r)^6); sigma=sqrt(sigma1*sigma2); epsilon=sqrt(epsilon1*epsilon2)"


def create_system(models, counts=None, box_nm=None, cutoff_nm=1.0):
    counts = counts or [1] * len(models)
    system = mm.System()
    top = app.Topology()
    chain = top.addChain()
    nb = mm.NonbondedForce()
    lj = mm.CustomNonbondedForce(LJ_EXPR)
    lj.addPerParticleParameter("sigma")
    lj.addPerParticleParameter("epsilon")
    bf = mm.HarmonicBondForce()
    af = mm.HarmonicAngleForce()
    tf = mm.PeriodicTorsionForce()
    rb = mm.RBTorsionForce()
    if box_nm is not None:
        length = float(box_nm)
        if not (length > 2 * cutoff_nm):
            raise ValueError("Failed check: length > 2 * cutoff_nm")
        system.setDefaultPeriodicBoxVectors(
            mm.Vec3(length, 0, 0), mm.Vec3(0, length, 0), mm.Vec3(0, 0, length)
        )
        top.setPeriodicBoxVectors(system.getDefaultPeriodicBoxVectors())
        nb.setNonbondedMethod(mm.NonbondedForce.PME)
        nb.setCutoffDistance(cutoff_nm)
        nb.setEwaldErrorTolerance(1e-5)
        lj.setNonbondedMethod(mm.CustomNonbondedForce.CutoffPeriodic)
        lj.setCutoffDistance(cutoff_nm)
        lj.setUseLongRangeCorrection(True)
    else:
        nb.setNonbondedMethod(mm.NonbondedForce.NoCutoff)
        lj.setNonbondedMethod(mm.CustomNonbondedForce.NoCutoff)
    nb.setUseDispersionCorrection(False)
    offset = 0
    for m, count in zip(models, counts):
        if not (m["schema"] == "opls-ion-v1" and m["mixing"] == "geometric"):
            raise ValueError("Failed check: m['schema'] == 'opls-ion-v1' and m['mixing'] == 'geometric'")
        for _ in range(count):
            residue = top.addResidue("ION", chain)
            ats = []
            for i, a in enumerate(m["atoms"]):
                system.addParticle(a["mass"])
                nb.addParticle(a["charge"], max(a["sigma_nm"], 1e-8), 0)
                lj.addParticle([a["sigma_nm"], a["epsilon_kj"]])
                ats.append(
                    top.addAtom(
                        a.get("name", a["element"] + str(i)), app.element.get_by_symbol(a["element"]), residue
                    )
                )
            for i, j, r, k in m["bonds"]:
                bf.addBond(offset + i, offset + j, r, k)
                top.addBond(ats[i], ats[j])
            for i, j, k, theta, force in m["angles"]:
                af.addAngle(offset + i, offset + j, offset + k, theta, force)
            for i, j, k, l, n, phase, force in m["torsions"]:
                tf.addTorsion(offset + i, offset + j, offset + k, offset + l, n, phase, force)
            for row in m.get("rb_torsions", []):
                rb.addTorsion(*(offset + int(i) for i in row[:4]), *row[4:])
            for i, j, q, s, e in m["exceptions"]:
                nb.addException(offset + i, offset + j, q, max(s, 1e-8), e)
                lj.addExclusion(offset + i, offset + j)
            offset += len(m["atoms"])
    for force in [nb, lj, bf, af, tf, rb]:
        system.addForce(force)
    if not (system.getNumConstraints() == 0):
        raise ValueError("Failed check: system.getNumConstraints() == 0")
    return top, system


def exceptions_from_bonds(atoms, bonds):
    nb = mm.NonbondedForce()
    for a in atoms:
        nb.addParticle(a["charge"], max(a["sigma_nm"], 1e-8), a["epsilon_kj"])
    nb.createExceptionsFromBonds([(int(b[0]), int(b[1])) for b in bonds], 0.5, 0.5)
    out = []
    for x in range(nb.getNumExceptions()):
        i, j, q, s, e = nb.getExceptionParameters(x)
        out.append(
            [
                i,
                j,
                q.value_in_unit(unit.elementary_charge**2),
                math.sqrt(atoms[i]["sigma_nm"] * atoms[j]["sigma_nm"]),
                e.value_in_unit(unit.kilojoule_per_mole),
            ]
        )
    return out


def energy(system, positions):
    integ = mm.VerletIntegrator(0.0005)
    context = mm.Context(system, integ, mm.Platform.getPlatformByName("Reference"))
    context.setPositions(np.array(positions) * unit.nanometer)
    state = context.getState(getEnergy=True, getForces=True)
    e = state.getPotentialEnergy().value_in_unit(unit.kilojoule_per_mole)
    force = state.getForces(asNumpy=True).value_in_unit(unit.kilojoule_per_mole / unit.nanometer)
    if not (math.isfinite(e) and np.isfinite(force).all()):
        raise ValueError("nonfinite energy/force")
    del context, integ
    return e
