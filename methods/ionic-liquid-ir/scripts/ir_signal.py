"""GPU current buffering and classical relative IR analysis (no QM corrections)."""

import numpy as np


C_CM_PS = 0.0299792458


def current_integrator(charges, step_fs=0.5, sample_fs=1.0):
    """One macro step advances sample_fs using full-step velocity Verlet substeps.

    Each atom's three buffer DOFs store one time sample, not atom velocities.
    The host reads that buffer only after a batch of <= particle-count samples.
    """
    import openmm as mm

    q = np.asarray(charges, dtype=float)
    n = len(q)
    substeps = round(sample_fs / step_fs)
    if substeps < 1 or abs(substeps * step_fs - sample_fs) >= 1e-12:
        raise ValueError("Sample interval must contain an integer number of MD steps")
    it = mm.CustomIntegrator(sample_fs * 0.001)
    for k in ["jx", "jy", "jz", "slot"]:
        it.addGlobalVariable(k, 0)
    for k in ["qx", "qy", "qz", "index", "buffer"]:
        it.addPerDofVariable(k, 0)
    for axis, k in enumerate(["qx", "qy", "qz"]):
        a = np.zeros((n, 3))
        a[:, axis] = q
        it.setPerDofVariableByName(k, a)
    it.setPerDofVariableByName("index", np.repeat(np.arange(n)[:, None], 3, axis=1))
    it.addGlobalVariable("capacity", n)
    it.addUpdateContextState()
    for _ in range(substeps):
        it.addComputePerDof("v", f"v+0.5*dt/{substeps}*f/m")
        it.addComputePerDof("x", f"x+dt/{substeps}*v")
        it.addComputePerDof("v", f"v+0.5*dt/{substeps}*f/m")
    for j, qname in zip(["jx", "jy", "jz"], ["qx", "qy", "qz"]):
        it.addComputeSum(j, qname + "*v")
    it.addComputePerDof("buffer", "select(delta(index-slot),vector(jx,jy,jz),buffer)")
    it.addComputeGlobal("slot", "slot+1")
    it.setKineticEnergyExpression("0.5*m*v*v")
    return it


def sample_batch(integrator, n):
    if not 0 < n <= integrator.getGlobalVariableByName("capacity"):
        raise ValueError("Invalid batch size")
    integrator.setGlobalVariableByName("slot", 0)
    integrator.step(n)
    values = np.asarray(integrator.getPerDofVariableByName("buffer"), dtype=float)[:n].copy()
    if not np.isfinite(values).all():
        raise ValueError("Nonfinite current")
    return values


def spectrum(current, sample_fs=1.0, correlation_ps=10.0):
    j = np.asarray(current, dtype=float)
    n = len(j)
    dt = sample_fs * 0.001
    if j.ndim != 2 or j.shape[1] != 3 or not np.isfinite(j).all():
        raise ValueError("Expected a finite N by 3 current array")
    if (
        not np.isfinite(dt)
        or dt <= 0
        or 0.5 / dt / C_CM_PS < 4000
        or not np.isfinite(correlation_ps)
        or correlation_ps < dt
    ):
        raise ValueError("Invalid sampling interval, Nyquist limit or lag window")
    lag = int(round(correlation_ps / dt))
    if n < 5 * lag:
        raise ValueError("Need at least five lag windows per spectrum")
    mean = j.mean(axis=0)
    j = j - mean
    nfft = 1 << (2 * n - 1).bit_length()
    ft = np.fft.rfft(j, n=nfft, axis=0)
    sums = np.fft.irfft(np.sum(ft.real**2 + ft.imag**2, axis=1), n=nfft)[: lag + 1]
    lags = np.arange(lag + 1)
    unbiased = sums / (n - lags)
    # A finite-record factor plus Bartlett lag window preserves a nonnegative PSD.
    # Save the unbiased ACF and the exact effective window, not a silently clipped spectrum.
    window = (1 - lags / n) * (1 - lags / lag)
    corr = unbiased * window
    even = np.concatenate([corr, corr[-2:0:-1]])
    raw = np.fft.rfft(even).real * dt
    tolerance = max(1.0, float(np.max(abs(raw)))) * 1e-10
    if raw.min() < -tolerance:
        raise ValueError("Negative spectral power")
    raw = np.maximum(raw, 0)  # floating-point roundoff only, bounded above.
    wn = np.fft.rfftfreq(len(even), dt) / C_CM_PS
    grid = np.arange(400.0, 4001.0)
    band = np.interp(grid, wn, raw)
    area = float(np.trapezoid(band, grid))
    if not np.isfinite(area) or area <= 0:
        raise ValueError("Invalid integrated band power")
    return dict(
        wavenumber_cm1=wn,
        power=raw,
        grid_cm1=grid,
        band_power=band,
        area_normalized=band / area,
        normalization_area=area,
        current_mean=mean,
        lag_ps=lags * dt,
        acf_unbiased=unbiased,
        effective_window=window,
    )


def half_distance(current, sample_fs=1.0, correlation_ps=10.0):
    mid = len(current) // 2
    left, right = (spectrum(j, sample_fs, correlation_ps) for j in (current[:mid], current[mid:]))
    grid = left["grid_cm1"]
    distance = float(np.trapezoid(abs(left["area_normalized"] - right["area_normalized"]), grid))
    return distance, dict(grid_cm1=grid, first=left["area_normalized"], second=right["area_normalized"])


if __name__ == "__main__":
    import argparse
    from pathlib import Path

    parser = argparse.ArgumentParser(
        description="Recompute a relative IR spectrum and its half-record stability from production current."
    )
    parser.add_argument("current", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    with np.load(args.current, allow_pickle=False) as data:
        j, dt = data["current"], float(data["sample_fs"])
    distance, halves = half_distance(j, dt)
    result = spectrum(j, dt)
    with args.output.open("xb") as stream:
        np.savez_compressed(
            stream, **result, first_half=halves["first"], second_half=halves["second"], L1=distance
        )
    print(f"Half-record L1 = {distance:.6f}")
