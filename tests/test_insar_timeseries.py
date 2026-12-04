"""HyP3 多期速率合成回归：已知线性形变应还原为同一 mm/yr。"""
from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path

import numpy as np
import rasterio
from rasterio.transform import Affine

from scripts import insar_hyp3_timeseries as ts

WAVELENGTH = ts.S1_WAVELENGTH_M


def _phase_for_mm(disp_mm: float) -> float:
    # d = -phase * λ * 1000 / (4π)  =>  phase = -d * 4π / (λ*1000)
    return -disp_mm * 4.0 * np.pi / (WAVELENGTH * 1000.0)


def _write(path: Path, data: np.ndarray) -> None:
    profile = {
        "driver": "GTiff", "height": data.shape[0], "width": data.shape[1],
        "count": 1, "dtype": "float32", "crs": "EPSG:32651",
        "transform": Affine(80, 0, 500000, 0, -80, 4100000), "nodata": np.nan,
    }
    with rasterio.open(path, "w", **profile) as dst:
        dst.write(data.astype("float32"), 1)


class TimeseriesVelocityTest(unittest.TestCase):
    def test_linear_velocity_is_recovered(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shape = (6, 6)
            products = []
            for index, (ref, sec) in enumerate((
                    (datetime(2025, 1, 1), datetime(2025, 1, 13)),
                    (datetime(2025, 1, 13), datetime(2025, 1, 25)))):
                prefix = (f"S1AA_{ref:%Y%m%d}T000000_{sec:%Y%m%d}T000000_"
                          f"VVP012_INT80_G_ueF_00{index}")
                phase_path = root / f"{prefix}_unw_phase.tif"
                corr_path = root / f"{prefix}_corr.tif"
                _write(phase_path, np.full(shape, _phase_for_mm(6.0)))
                _write(corr_path, np.full(shape, 0.8))
                products.append({
                    "prefix": prefix,
                    "phase": phase_path,
                    "corr": corr_path,
                    "reference": ref,
                    "secondary": sec,
                    "days": (sec - ref).days,
                })
            chain = {
                "start": products[0]["reference"],
                "end": products[-1]["secondary"],
                "products": products,
                "out_dir": str(root / "out"),
            }
            report = ts._velocity(chain, min_coherence=0.35,
                                  wavelength_m=WAVELENGTH)
            self.assertEqual(len(report["pairs"]), 2)
            expected = 6.0 / 12.0 * 365.25
            self.assertAlmostEqual(report["vel_median_mm_yr"], expected, places=3)
            with rasterio.open(report["velocity_tif"]) as ds:
                values = ds.read(1)
            self.assertTrue(np.allclose(values, expected, atol=0.01))


if __name__ == "__main__":
    unittest.main()