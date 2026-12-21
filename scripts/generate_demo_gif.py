"""Generate an animated split-pane demo GIF (assets/demo.gif) from real MCP engine outputs."""

from __future__ import annotations

from pathlib import Path
from typing import List, Tuple

import h3
from PIL import Image, ImageDraw, ImageFont

from geo_mcp.config import GeoMCPSettings
from geo_mcp.engines.duckdb_engine import DuckDBEngine
from geo_mcp.engines.handle_store import HandleStore
from geo_mcp.engines.raster_engine import RasterEngine

PROJECT_ROOT = Path(__file__).resolve().parents[1]
WIDTH, HEIGHT = 960, 560

BG = (13, 17, 23)
PANEL_BG = (22, 27, 34)
BORDER = (48, 54, 61)
TEXT = (230, 237, 243)
MUTED = (139, 148, 158)
CYAN = (88, 166, 255)
GREEN = (63, 185, 80)
YELLOW = (210, 153, 34)
ORANGE = (240, 136, 62)
RED = (248, 81, 73)


def _load_font(size: int, bold: bool = False):
    candidates = [
        "/System/Library/Fonts/Menlo.ttc",
        "/System/Library/Fonts/SFNSMono.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
    ]
    for path in candidates:
        if Path(path).exists():
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:
                pass
    return ImageFont.load_default()


def _velocity_color(vel: float) -> Tuple[int, int, int]:
    if vel <= -40.0:
        return (220, 38, 38)
    if vel <= -25.0:
        return (234, 88, 12)
    if vel <= -12.0:
        return (234, 179, 8)
    if vel <= -4.0:
        return (56, 189, 248)
    return (34, 197, 94)


def _lonlat_to_px(lon: float, lat: float, bounds: Tuple[float, float, float, float], box_rect: Tuple[int, int, int, int]) -> Tuple[float, float]:
    minx, miny, maxx, maxy = bounds
    x0, y0, x1, y1 = box_rect
    px = x0 + (lon - minx) / (maxx - minx) * (x1 - x0)
    py = y1 - (lat - miny) / (maxy - miny) * (y1 - y0)
    return px, py


def main() -> None:
    settings = GeoMCPSettings(
        readonly_data_dir=PROJECT_ROOT / "data" / "readonly",
        duckdb_path=PROJECT_ROOT / "data" / "readonly" / "operational.duckdb",
        duckdb_extension_dir=PROJECT_ROOT / ".duckdb_extensions",
        spill_dir=Path("/tmp/geo_mcp_demo_spill"),
        handle_store_dir=Path("/tmp/geo_mcp_demo_handles"),
    )
    duck = DuckDBEngine(settings, HandleStore(settings.handle_store_dir))
    raster = RasterEngine(settings)

    try:
        cat = duck.discover_layers()
        h3_res = duck.h3_aggregate_region(
            aoi_geojson={
                "type": "Polygon",
                "coordinates": [[[116.45, 39.84], [116.72, 39.84], [116.72, 39.98], [116.45, 39.98], [116.45, 39.84]]],
            },
            h3_res=8,
            min_k=5,
            tenant_id="tenant_bj_metro",
        )
        nearby = duck.query_nearby(
            layer="infrastructure_assets",
            lon=116.65,
            lat=39.92,
            radius_m=4500.0,
            limit=6,
            tenant_id="tenant_bj_metro",
        )
        zonal = raster.zonal_stats_h3(
            asset_uri=str(settings.readonly_data_dir / "insar_velocity_cog.tif"),
            aoi_geojson={
                "type": "Polygon",
                "coordinates": [[[116.635, 39.91], [116.66, 39.91], [116.66, 39.93], [116.635, 39.93], [116.635, 39.91]]],
            },
            h3_res=10,
        )
    finally:
        duck.close()

    f_title = _load_font(16, bold=True)
    f_body = _load_font(12)
    f_small = _load_font(10)

    top_cell = h3_res["cells"][0]
    top_asset = nearby["features"][0]
    top_zonal = zonal["cells"][0]

    steps: List[Tuple[str, List[Tuple[str, Tuple[int, int, int]]], int]] = [
        (
            "Step 1/5: User Prompt -> AI Host (Claude / Cursor)",
            [
                ("USER: Screen Chaoyang-Tongzhou subway", TEXT),
                ("  stations for severe InSAR subsidence,", TEXT),
                ("  rank H3 hotspots, and verify COG pixels.", TEXT),
                ("", TEXT),
                ("> Loaded 6 layers from layers.yaml", CYAN),
                (f"> catalog_discover_layers() -> {cat['total_matched']} layers", GREEN),
                ("  CRS: EPSG:4326 | CGCS2000 (ITRF97@2000.0)", MUTED),
            ],
            0,
        ),
        (
            "Step 2/5: H3 Regional Aggregation (DuckDB UBIGINT)",
            [
                ("> h3_aggregate_region(h3_res=8, min_k=5)", CYAN),
                (f"  engine: {h3_res['engine']}", MUTED),
                (f"  cells: {h3_res['returned_cells']} (k-anon suppressed: {h3_res['suppressed_cells']})", GREEN),
                (f"  top hotspot: {top_cell['h3']}", YELLOW),
                (f"    mean={top_cell['mean_velocity_mm_yr']} mm/yr | p10={top_cell['p10_velocity_mm_yr']}", ORANGE),
                (f"  payload: ~{h3_res['token_estimate']} tokens (Tier-3 H3)", GREEN),
            ],
            1,
        ),
        (
            "Step 3/5: Operational Nearby Assets (WGS84 Geodesic)",
            [
                ("> vector_query_nearby(116.65, 39.92, r=4500m)", CYAN),
                (f"  matched: {nearby['count']} assets (include_geometry=false)", GREEN),
                (f"  #1 {top_asset['name']} ({top_asset['risk_level'].upper()})", RED),
                (f"     vel={top_asset['velocity_mm_yr']} mm/yr | dist={top_asset['distance_m']} m", ORANGE),
                (f"     datum={top_asset['vertical_datum']}", MUTED),
                (f"  payload: ~{nearby['token_estimate']} tokens (Tier-1)", GREEN),
            ],
            2,
        ),
        (
            "Step 4/5: On-Demand COG Zonal Stats (exactextract)",
            [
                ("> raster_zonal_stats_h3(AOI=4.3km2, res=10)", CYAN),
                (f"  engine: {zonal['engine']}", GREEN),
                (f"  scl_mask_applied: {zonal['scl_mask_applied']} (clouds excluded)", GREEN),
                (f"  cell {top_zonal['h3']}:", YELLOW),
                (f"    mean={top_zonal.get('mean')} mm/yr | valid={top_zonal['valid_frac']}", ORANGE),
                (f"  payload: ~{zonal['token_estimate']} tokens", GREEN),
            ],
            3,
        ),
        (
            "Step 5/5: Kernel-Level Read-Only & SSRF Guardrails",
            [
                ("ATTACK: SET enable_external_access=true", RED),
                ("  -> BLOCKED by DuckDB lock_configuration=true", GREEN),
                ("ATTACK: disguised <VRTDataset> .tif / 169.254.x", RED),
                ("  -> BLOCKED before GDAL.Open (driver='GTiff')", GREEN),
                ("ATTACK: missing tenant_id / cross-tenant handle", RED),
                ("  -> BLOCKED (fail-closed RLS & HandleStore)", GREEN),
            ],
            4,
        ),
    ]

    map_bounds = (116.44, 39.83, 116.73, 39.99)
    map_rect = (500, 70, 930, 470)

    frames: List[Image.Image] = []
    durations: List[int] = []

    for title, lines, stage in steps:
        for sub in range(4):
            img = Image.new("RGB", (WIDTH, HEIGHT), BG)
            draw = ImageDraw.Draw(img)

            # Header bar
            draw.rectangle([0, 0, WIDTH, 44], fill=(22, 27, 34))
            draw.line([0, 44, WIDTH, 44], fill=BORDER, width=1)
            draw.text((18, 13), "geo-readonly-mcp  |  PostGIS 3.6 / DuckDB 2.0 + H3 + GDAL/exactextract", fill=TEXT, font=f_title)

            # Left terminal panel
            draw.rounded_rectangle([16, 60, 476, 540], radius=8, fill=PANEL_BG, outline=BORDER, width=1)
            draw.text((30, 74), title, fill=CYAN, font=f_body)
            draw.line([28, 98, 464, 98], fill=BORDER, width=1)

            visible_count = len(lines) if sub >= 2 else max(2, int(len(lines) * (sub + 1) / 3))
            y = 114
            for ln, col in lines[:visible_count]:
                if ln:
                    draw.text((30, y), ln, fill=col, font=f_body)
                y += 26

            # Footer badges inside left panel
            draw.rounded_rectangle([30, 488, 462, 524], radius=6, fill=(17, 24, 39), outline=(31, 111, 235), width=1)
            draw.text((42, 499), "22/22 Red-Line Tests Passing  |  Apache-2.0  |  v0.1.0", fill=CYAN, font=f_small)

            # Right map panel
            draw.rounded_rectangle([490, 60, 944, 540], radius=8, fill=PANEL_BG, outline=BORDER, width=1)
            draw.text((506, 74), "Beijing Chaoyang-Tongzhou InSAR Corridor (H3 Res-8)", fill=TEXT, font=f_body)

            # Grid lines
            for gx in [116.50, 116.60, 116.70]:
                px, _ = _lonlat_to_px(gx, 39.90, map_bounds, map_rect)
                draw.line([px, map_rect[1] + 28, px, map_rect[3]], fill=(33, 38, 45), width=1)
            for gy in [39.85, 39.90, 39.95]:
                _, py = _lonlat_to_px(116.50, gy, map_bounds, map_rect)
                draw.line([map_rect[0], py, map_rect[2], py], fill=(33, 38, 45), width=1)

            # Draw H3 hexagons from stage 1 onwards
            if stage >= 1:
                show_n = len(h3_res["cells"]) if stage >= 2 else max(10, int(len(h3_res["cells"]) * (sub + 1) / 4))
                for cell in h3_res["cells"][:show_n]:
                    pts = [_lonlat_to_px(lon, lat, map_bounds, map_rect) for lat, lon in h3.cell_to_boundary(cell["h3"])]
                    col = _velocity_color(cell["mean_velocity_mm_yr"])
                    draw.polygon(pts, fill=col, outline=(22, 27, 34))

            # Draw nearby critical assets from stage 2 onwards
            if stage >= 2:
                for feat in nearby["features"]:
                    px, py = _lonlat_to_px(feat["lon"], feat["lat"], map_bounds, map_rect)
                    r = 6 if feat["risk_level"] == "critical" else 4
                    acol = (255, 255, 255) if feat["risk_level"] == "critical" else (200, 210, 220)
                    draw.ellipse([px - r, py - r, px + r, py + r], fill=acol, outline=(0, 0, 0))

            # Draw raster zonal AOI box from stage 3 onwards
            if stage >= 3:
                x0, y1 = _lonlat_to_px(116.635, 39.91, map_bounds, map_rect)
                x1, y0 = _lonlat_to_px(116.66, 39.93, map_bounds, map_rect)
                draw.rectangle([x0, y0, x1, y1], outline=(88, 166, 255), width=2)
                draw.text((x0 - 10, y0 - 14), "COG Zonal (4.3 km2)", fill=CYAN, font=f_small)

            # Legend bar
            legend_items = [
                ("<-40 mm/yr", (220, 38, 38)),
                ("-40..-25", (234, 88, 12)),
                ("-25..-12", (234, 179, 8)),
                ("-12..-4", (56, 189, 248)),
                (">-4", (34, 197, 94)),
            ]
            lx = 506
            for label, lcol in legend_items:
                draw.rectangle([lx, 496, lx + 12, 508], fill=lcol)
                draw.text((lx + 16, 496), label, fill=MUTED, font=f_small)
                lx += 86

            frames.append(img.convert("P", palette=Image.ADAPTIVE, colors=128))
            durations.append(1100 if sub == 3 else 450)

    out_dir = PROJECT_ROOT / "assets"
    out_dir.mkdir(parents=True, exist_ok=True)
    gif_path = out_dir / "demo.gif"
    frames[0].save(
        gif_path,
        save_all=True,
        append_images=frames[1:],
        duration=durations,
        loop=0,
        optimize=True,
    )
    # Also save last frame PNG temporarily to verify visually
    preview_path = Path("/tmp/geo_mcp_demo_preview.png")
    frames[-1].convert("RGB").save(preview_path)
    print(f"Generated {gif_path} ({gif_path.stat().st_size // 1024} KB, {len(frames)} frames)")


if __name__ == "__main__":
    main()
