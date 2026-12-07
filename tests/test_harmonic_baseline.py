"""Stage 2 分模态处理器回归测试（合成数据，不访问网络）。"""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date
from pathlib import Path

import numpy as np
from rasterio.transform import from_origin

from mining_watch import harmonic_baseline as hb
from mining_watch import modality_processors as mp
from scripts import build_yantai_harmonic_baselines as build


def _monthly_dates(start_year: int, n: int) -> list[str]:
    out = []
    y, m = start_year, 1
    for _ in range(n):
        out.append(f"{y:04d}-{m:02d}-15")
        m += 1
        if m > 12:
            m = 1
            y += 1
    return out


class HarmonicBaselineTest(unittest.TestCase):
    def _synthetic(self, h=6, w=5, n=30):
        dates = _monthly_dates(2022, n)
        origin = date(2022, 1, 1)
        t = np.array([hb._as_year(d, origin) for d in dates])
        x = hb.design_matrix(t)
        beta = np.zeros((h * w, 6))
        beta[:, 0] = 0.25          # b0
        beta[:, 1] = 0.02          # 缓慢趋势
        beta[:, 2] = 0.04          # 年周期 cos
        beta[:, 4] = 0.02          # 半年周期 cos
        noise = np.random.default_rng(7).normal(0, 0.004, size=(n, h * w))
        series = (x @ beta.T + noise).reshape(n, h, w)
        return dates, series, beta.reshape(h, w, 6)

    def test_k2_fit_and_online_residual(self):
        dates, series, true_beta = self._synthetic()
        fit = hb.fit_harmonic(series, dates)
        self.assertEqual(fit.beta.shape, series.shape[1:] + (6,))
        np.testing.assert_allclose(fit.beta[..., 0], true_beta[..., 0], atol=0.01)
        np.testing.assert_allclose(fit.beta[..., 2], true_beta[..., 2], atol=0.01)

        when = "2025-07-15"
        expected = hb.predict(fit, when)
        obs = expected + 0.2
        r, z = hb.residual_z(fit, when, obs)
        self.assertTrue(np.allclose(r, 0.2, atol=0.02), r)
        # min_mad=0.025 把低波动像元的分母托住；0.2 残差约 8σ，而非旧口径的 >20σ。
        self.assertTrue(np.all(z > 5), z.min())

    def test_trend_modes_do_not_apply_b1_to_seasonality(self):
        dates, series, _ = self._synthetic(n=24)
        fit = hb.fit_harmonic(series, dates)
        raw = hb.predict(fit, "2025-07-15", trend_mode="raw")
        clamped = hb.predict(fit, "2025-07-15", trend_mode="clamp",
                             trend_end="2024-12-31")
        zeroed = hb.predict(fit, "2025-07-15", trend_mode="zero")
        # clamp 与 zero 只改 b1*t 项：zero 把整项清零，clamp 保留到基线期末。
        origin = date(2022, 1, 1)
        t_end = hb._as_year("2024-12-31", origin)
        diff = np.asarray(clamped) - np.asarray(zeroed)
        expected = np.asarray(fit.beta[..., 1]) * t_end
        np.testing.assert_allclose(diff, expected, rtol=0.05, atol=0.004)
        self.assertFalse(np.allclose(raw, zeroed))

    def test_empirical_bayes_shrinks_resid_mad(self):
        """活跃像元高 rmad 向背景中位数收缩，稳定像元适度抬高。"""
        beta = np.zeros((3, 1, 6))
        beta[..., 0] = 0.2
        fit = hb.HarmonicFit(
            beta=beta,
            resid_median=np.zeros((3, 1)),
            resid_mad=np.array([[0.060], [0.020], [0.040]]),
            origin="2022-01-01",
            shape=(3, 1),
        )
        base = hb.residual_scale(fit, min_mad=0.001)
        shrunk = hb.residual_scale(fit, min_mad=0.001, shrink_alpha=0.5)
        self.assertLess(shrunk[0], base[0])     # 高波动像元收缩
        self.assertGreater(shrunk[1], base[1])  # 低波动像元抬高
        np.testing.assert_allclose(shrunk[2], base[2], rtol=1e-6)

        capped = hb.residual_scale(fit, min_mad=0.001, shrink_alpha=0.5,
                                   max_mad=0.040)
        self.assertLessEqual(capped[0], 1.4826 * 0.040 + 1e-9)
        self.assertGreaterEqual(capped[1], 0.001)

        when = "2025-07-15"
        expected = hb.predict(fit, when)
        obs = expected + 0.20
        _, z_base = hb.residual_z(fit, when, obs, min_mad=0.001)
        _, z_shrunk = hb.residual_z(fit, when, obs, min_mad=0.001,
                                    shrink_alpha=0.5)
        self.assertGreater(z_shrunk[0], z_base[0])   # 分母收缩→活跃像元 z 抬高
        self.assertLess(z_shrunk[1], z_base[1])      # 分母抬高→稳定像元 z 降低

    def test_huber_resists_outliers(self):
        dates, series, _ = self._synthetic(n=24)
        contaminated = series.copy()
        contaminated[3, :, :] += 0.8   # 薄云/翻耕异常
        fit_huber = hb.fit_harmonic(contaminated, dates, huber_k=1.345)
        fit_ols = hb.fit_harmonic(contaminated, dates, huber_k=1e9)
        clean = hb.fit_harmonic(series, dates)
        err_huber = np.nanmean(np.abs(fit_huber.beta - clean.beta))
        err_ols = np.nanmean(np.abs(fit_ols.beta - clean.beta))
        self.assertLess(err_huber, err_ols)

    def test_stratified_z_uses_per_stratum_background(self):
        rng = np.random.default_rng(11)
        values = np.zeros((20, 20))
        strata = np.zeros((20, 20), dtype=int)
        strata[:, 10:] = 1
        values[:, :10] = rng.normal(0.0, 0.02, size=(20, 10))
        values[:, 10:] = rng.normal(1.0, 0.02, size=(20, 10))
        z = hb.stratified_z(values, strata, np.isfinite(values), min_pixels=20)
        self.assertLess(abs(float(np.nanmedian(z[:, :10]))), 0.5)
        self.assertLess(abs(float(np.nanmedian(z[:, 10:]))), 0.5)

    def test_cusum_needs_persistence_or_strong_signal(self):
        state = hb.CusumState.initialize((2, 2))
        d = np.full((2, 2), 6.0)
        state, info = hb.update_cusum(state, d, when="2026-01-01")
        self.assertTrue(info["alarm"].all())
        self.assertFalse(info["confirmed"].any(), "单景 6σ 不足以确认")

        state, info = hb.update_cusum(state, d, when="2026-01-20")
        self.assertTrue(info["confirmed"].all(), "连续两景且跨度≥15 天应确认")

        strong = hb.CusumState.initialize((1, 1))
        _, info = hb.update_cusum(strong, np.array([[9.0]]), when="2026-02-01")
        self.assertTrue(info["confirmed"].all(), "单景极强突变可直接确认")

        # 单景硬穿关闭：同样的 9σ 不再确认。
        strong_off = hb.CusumState.initialize((1, 1))
        state_off, info = hb.update_cusum(
            strong_off, np.array([[9.0]]), when="2026-02-01", strong_z=None)
        self.assertFalse(info["confirmed"].any())
        # 极端输入限幅，不能把 S 顶到不可衰减。
        state_clip, info_clip = hb.update_cusum(
            strong_off, np.array([[1e6]]), when="2026-02-01", strong_z=None,
            d_clip=10.0)
        self.assertLessEqual(float(info_clip["d"].max()), 10.0)
        self.assertLessEqual(float(state_clip.s.max()), 9.5)

    def test_cusum_resets_first_alarm_after_valid_decay(self):
        state = hb.CusumState.initialize((1, 1))
        state, info = hb.update_cusum(
            state, np.array([[6.0]]), when="2026-01-01", strong_z=None)
        self.assertTrue(info["alarm"].all())
        first_jan = int(state.first_alarm[0, 0])
        self.assertGreater(first_jan, 0)

        # 01-05 有效且衰减：必须清空 first_alarm，阻断跨月残留。
        state, info = hb.update_cusum(
            state, np.array([[-9.0]]), when="2026-01-05", strong_z=None)
        self.assertFalse(info["alarm"].any())
        self.assertEqual(int(state.first_alarm[0, 0]), 0)
        self.assertEqual(int(state.streak[0, 0]), 0)

        # 02-01、02-02 再次报警：只能从 02-01 重新起算，跨度 1 天不确认。
        state, info = hb.update_cusum(
            state, np.array([[6.0]]), when="2026-02-01", strong_z=None)
        self.assertTrue(info["alarm"].all())
        state, info = hb.update_cusum(
            state, np.array([[6.0]]), when="2026-02-02", strong_z=None)
        self.assertFalse(info["confirmed"].any())
        self.assertEqual(float(info["span_days"][0, 0]), 1.0)

    def test_cusum_cloud_gap_keeps_alarm_state(self):
        state = hb.CusumState.initialize((1, 1))
        state, _ = hb.update_cusum(
            state, np.array([[6.0]]), when="2026-01-01", strong_z=None)
        # 01-10 云掩膜：streak/first_alarm 不得被清零。
        state, info = hb.update_cusum(
            state, np.array([[np.nan]]), when="2026-01-10", strong_z=None)
        self.assertFalse(info["alarm"].any())
        self.assertEqual(int(state.streak[0, 0]), 1)
        self.assertGreater(int(state.first_alarm[0, 0]), 0)
        # 01-20 再次有效报警：连续第 2 景，跨度 19 天，应确认。
        state, info = hb.update_cusum(
            state, np.array([[6.0]]), when="2026-01-20", strong_z=None)
        self.assertTrue(info["confirmed"].all())
        self.assertEqual(float(info["span_days"][0, 0]), 19.0)

    def test_parameter_pack_roundtrip(self):
        dates, series, _ = self._synthetic(n=12)
        fit = hb.fit_harmonic(series, dates)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "harmonic_baseline_test.tif"
            hb.write_parameter_pack(path, fit, crs="EPSG:32651",
                                    transform=from_origin(500000, 4100000, 20, 20))
            loaded = hb.read_parameter_pack(path)
        np.testing.assert_allclose(loaded.beta, fit.beta, equal_nan=True)
        np.testing.assert_allclose(loaded.resid_mad, fit.resid_mad, equal_nan=True)
        self.assertEqual(loaded.origin, fit.origin)

    def test_verify_existing_adds_origin_and_manifest(self):
        import rasterio

        dates, series, _ = self._synthetic(n=12)
        fit = hb.fit_harmonic(series, dates)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 模拟 GEE 导出：8 波段、EPSG:32651，但没有 origin 标签。
            for index in ("bsi", "ndvi"):
                path = root / f"harmonic_baseline_zhaoyuan_{index}.tif"
                data = np.concatenate([
                    fit.beta.reshape(*fit.shape, 6).transpose(2, 0, 1),
                    fit.resid_median[None, ...], fit.resid_mad[None, ...],
                ]).astype("float32")
                with rasterio.open(
                        path, "w", driver="GTiff", height=fit.shape[0],
                        width=fit.shape[1], count=8, dtype="float32",
                        crs="EPSG:32651",
                        transform=from_origin(500000, 4100000, 20, 20),
                        nodata=np.nan) as ds:
                    ds.write(data)
            code = build.main(["--verify-existing", "--out", str(root)])
            self.assertEqual(code, 0)
            with rasterio.open(
                    root / "harmonic_baseline_zhaoyuan_bsi.tif") as ds:
                self.assertEqual(ds.tags().get("origin"), "2022-01-01")
            manifest = json.loads(
                (root / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["status"], "ok")
            self.assertEqual(manifest["aois_complete"], 1)
            self.assertEqual(len(manifest["packs"]), 2)
            self.assertTrue(all(pack["sha256"] for pack in manifest["packs"]))


class ModalityProcessorsTest(unittest.TestCase):
    def test_dw_trajectory_bare_shift_and_iqr(self):
        t, h, w = 8, 4, 4
        pre = np.zeros((t, 9, h, w))
        post = np.zeros((t, 9, h, w))
        pre[:, 4] = 0.8          # 前期耕地
        pre[:, 7] = 0.05
        post[:, 7] = 0.7         # 后期裸地
        post[:, 4] = 0.1
        # 目标期季节震荡：奇偶景 crops 交替
        post[::2, 4] = 0.6
        post[1::2, 4] = 0.05
        out = mp.process_dw_trajectory(pre, post)
        self.assertGreater(float(np.nanmedian(out["dw_bare_shift"])), 0.5)
        self.assertGreater(float(np.nanmedian(out["dw_crops_iqr"])), 0.2)
        self.assertTrue(np.all(out["dw_valid_scenes"] == t))
        self.assertGreater(float(np.nanmedian(out["dw_js_divergence"])), 0.1)

    def test_alphaearth_prototypes_and_direction(self):
        rng = np.random.default_rng(3)
        base = rng.normal(size=64)
        base = base / np.linalg.norm(base)
        u = rng.normal(size=64)
        u = u - np.dot(u, base) * base
        u = u / np.linalg.norm(u)
        now_vec = base + 0.5 * u
        now_vec = now_vec / np.linalg.norm(now_vec)
        mine = now_vec
        background = base
        greenhouse = rng.normal(size=64)
        greenhouse = greenhouse / np.linalg.norm(greenhouse)
        now = np.tile(now_vec[:, None, None], (1, 3, 3))
        emb_base = np.tile(base[:, None, None], (1, 3, 3))
        out = mp.process_alphaearth_prototypes(
            emb_base, now,
            {"mine": mine, "background": background, "greenhouse": greenhouse})
        self.assertGreater(out["ae_mine_similarity"], 0.99)
        self.assertGreater(out["ae_mining_direction"], 0)
        self.assertLess(out["ae_cosine_dist"], 0.2)

    def test_s1_linear_domain_and_polarimetry(self):
        pre_vv = np.full((5, 5), -12.0)
        pre_vh = np.full((5, 5), -18.0)
        post_vv = pre_vv.copy()
        post_vv[:, 2:] = -6.0
        post_vh = pre_vh.copy()
        out = mp.process_s1_grd(pre_vv, pre_vh, post_vv, post_vh,
                                rain_mm=15.0)
        self.assertGreater(float(np.nanmax(out["dvv_db"])), 5.0)
        self.assertTrue(np.all((out["rvi4s1"] >= 0) & (out["rvi4s1"] <= 1)))
        self.assertTrue(out["rain_flag"])

    def test_insar_dual_detects_local_ccd_and_funnel(self):
        h = w = 20
        yy, xx = np.mgrid[0:h, 0:w]
        vel = -2.0 - 0.5 * (xx + yy) / 20.0
        inner = np.zeros((h, w), dtype=bool)
        inner[8:12, 8:12] = True
        vel[inner] -= 25.0          # 局部沉降漏斗
        coh = np.full((h, w), 0.8)
        out = mp.process_insar_dual(vel, coh, inner_mask=inner,
                                    ring_mask=~inner)
        self.assertLess(out["d1_funnel_contrast_mm_yr"], -10.0)
        self.assertEqual(out["d2_status"], "stable")

        coh_ccd = coh.copy()
        coh_ccd[inner] = 0.10
        pre_coh = np.full((h, w), 0.8)
        out_ccd = mp.process_insar_dual(vel, coh_ccd, inner_mask=inner,
                                        ring_mask=~inner, coherence_pre=pre_coh)
        self.assertEqual(out_ccd["d2_status"], "local_ccd")
        self.assertTrue(out_ccd["d2_ccd"])

        coh_env = np.full((h, w), 0.20)
        out_env = mp.process_insar_dual(vel, coh_env, inner_mask=inner,
                                        ring_mask=~inner)
        self.assertEqual(out_env["d2_status"], "env_decorrelation")

    def test_dem_rim_profile_flags_pit(self):
        h = w = 20
        dem = np.full((h, w), 100.0)
        inner = np.zeros((h, w), dtype=bool)
        inner[8:12, 8:12] = True
        rim = np.zeros((h, w), dtype=bool)
        rim[6:8, 6:14] = True
        rim[12:14, 6:14] = True
        dem[inner] = 80.0
        dem[rim] = 120.0
        slope = np.full((h, w), 2.0)
        slope[rim] = 22.0
        tpi = np.zeros((h, w))
        tpi[inner] = -5.0
        out = mp.process_dem_rim_profile(dem, slope, inner, rim, tpi100=tpi)
        self.assertTrue(out["pit_morphology"])
        self.assertGreaterEqual(out["rim_floor_relief_m"], 8.0)

    def test_viirs_ring_and_urban_gate(self):
        out = mp.process_viirs_ring(8.0, 2.0, history_core=np.full(12, 2.0),
                                    cf_cvg=6)
        self.assertAlmostEqual(out["L_net"], 6.0)
        self.assertTrue(out["f09_valid"])
        self.assertGreater(out["viirs_z"], 5)

        urban = mp.process_viirs_ring(15.0, 12.0, cf_cvg=6)
        self.assertFalse(urban["f09_valid"])
        self.assertEqual(urban["f09_invalid_reason"], "urban_light_overflow")


if __name__ == "__main__":
    unittest.main()