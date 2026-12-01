"""Team logo (web/assets/logo-720.png, BJ 2026-11-26) as colour inlays (2 layers, white 3; pocket 0.6) in the front wall's top row.
The logo sits on a black card (was white until BJ 2026-11-26 17:56) 587 x 185 mm (viewer X -293.5..293.5, z 395..580). build_frame.py cuts the card pocket out of
tiles 110_tile_F_c1..c4_r3; this script fills it: black (card), red, blue, white highlights, green, one STL per colour per tile, in the
tile's print frame (outer face on the bed), so make_plate.py can group them ("tile.stl+ink.stl+...").
Run after build_frame.py:  python3 make_logo_inks.py [logo.png]   -> print/110_tile_F_c*_r3_ink{w,r,b,k,g,f}_PRINT_1.stl (f = red backfill), logo_preview.png
"""
import sys, json
from pathlib import Path
import numpy as np, cv2, trimesh
from PIL import Image, ImageFilter
from shapely.geometry import Polygon, box as sbox
from shapely.ops import unary_union

HERE = Path(__file__).resolve().parent
SRC = Path(sys.argv[1]) if len(sys.argv) > 1 else HERE / 'logo-720.png'
CARD_X, CARD_Z, INK_T = (-293.5, 293.5), (395.0, 580.0), 0.6     # INK_T = pocket depth in the tile (build_frame.py), unchanged
# BJ 2026-12-01 (P25 v5): "for the color only needs 2-3 layers". Colours are 2 layers (0.4 at 0.2 mm layers); white keeps 3 layers
# (0.6) because 2 layers of white over the red tile shows pink. The 0.2 left under the colours is backfilled in red (slot 1, the
# tile's own filament, so no extra AMS swap): its own part, 110_tile_F_c*_r3_inkf, so the tile STLs stay byte-identical.
COLOUR_T = {'w': 0.6}; COLOUR_T_DEFAULT = 0.4
ROW_Z = (373.0, 612.0); COLS_F = [(-336.0, -180.0), (-180.0, 0.0), (0.0, 180.0), (180.0, 336.0)]     # world x
PAL = {'r': [(228, 35, 28), (150, 40, 40), (225, 110, 40)], 'b': [(25, 120, 235), (30, 60, 150)], 'k': [(35, 35, 38), (90, 90, 95)],
       'g': [(165, 200, 70), (120, 150, 50)], 'w': [(255, 255, 255), (225, 225, 230)]}
RGB = {'f': (201, 26, 9), 'w': (245, 245, 245), 'r': (201, 26, 9), 'b': (30, 95, 201), 'k': (27, 27, 27), 'g': (120, 170, 50)}
UP = 4
BRICK_X, OUTLINE = -195.0, 1.6     # the bricks are left of this viewer X; outline width
import os
CARD = os.environ.get('LOGO_CARD', 'k')          # card colour: 'k' black card, 'r' no card (the red tile shows through)


def vector_bricks():
    """BJ 2026-11-30: the traced left bricks came out speckled (the source is a small shaded render).
    Redrawn as clean flat bricks in the same spot: blue 2x4 with a red 2x2 on it, and the tilted green 1x2.
    Viewer (X, z) mm, oblique view (depth offset 10, 8 per 2 studs). Returned back to front as (colour, polygon)."""
    from shapely.geometry import Polygon as P_, Point
    from shapely.affinity import scale as sc, rotate as rot, translate as tr
    D = (11.0, 9.0)

    def brick(x0, z0, w, h, col, studs, dep=1.0):
        dx, dz = D[0] * dep, D[1] * dep
        front = P_([(x0, z0), (x0 + w, z0), (x0 + w, z0 + h), (x0, z0 + h)])
        top = P_([(x0, z0 + h), (x0 + w, z0 + h), (x0 + w + dx, z0 + h + dz), (x0 + dx, z0 + h + dz)])
        side = P_([(x0 + w, z0), (x0 + w + dx, z0 + dz), (x0 + w + dx, z0 + h + dz), (x0 + w, z0 + h)])
        out = [(col, side), (col, top), (col, front)]
        for (u, v) in studs:                       # u along the width, v into the depth (0..1)
            cx, cz = x0 + u * w + v * dx, z0 + h + v * dz
            base = sc(Point(cx, cz).buffer(1.0), 4.0, 2.0)
            cap = tr(base, 0, 3.0)
            body = P_([(cx - 4.0, cz), (cx + 4.0, cz), (cx + 4.0, cz + 3.0), (cx - 4.0, cz + 3.0)])
            out += [(col, base.union(body)), (col, cap)]
        return out
    # blue 2x4 (front-left at X -290, z 436), only its right 4 studs show; red 2x2 on its front-left half
    els = brick(-292.0, 416.0, 66.0, 20.0, 'b', [(0.625, 0.75), (0.875, 0.75), (0.625, 0.25), (0.875, 0.25)])
    els += brick(-289.0, 436.0, 33.0, 21.0, 'r', [(0.25, 0.75), (0.75, 0.75), (0.25, 0.25), (0.75, 0.25)])
    # green 1x2: drawn level, then tipped 35 deg like the source, centred at (-233, 510)
    g = brick(-16.0, -7.5, 32.0, 15.0, 'g', [(0.25, 0.5), (0.75, 0.5)], dep=0.6)
    els += [(c, tr(rot(q, 35, origin=(0, 0)), -236.0, 510.0)) for c, q in g]
    return els


def labels():
    im = Image.open(SRC).convert('RGBA')
    im = im.resize((im.width * UP, im.height * UP), Image.LANCZOS)
    a = np.asarray(im).astype(float)
    keys = [k for k, v in PAL.items() for _ in v]; cols = np.array([c for v in PAL.values() for c in v], float)
    d = ((a[:, :, None, :3] - cols[None, None]) ** 2).sum(-1)
    lab = np.array([list(PAL).index(k) for k in keys])[d.argmin(-1)]
    W, K = list(PAL).index('w'), list(PAL).index('k')
    lab[a[:, :, 3] < 128] = W
    lab = np.asarray(Image.fromarray(lab.astype(np.uint8)).filter(ImageFilter.ModeFilter(9))).copy()
    # BJ 2026-11-26: the logo's white background is transparent and the card is black. Background = white joined to the border;
    # white inside the artwork (the gloss highlights) stays white.
    n, cc = cv2.connectedComponents((lab == W).astype(np.uint8), connectivity=4)
    edge = set(np.unique(np.r_[cc[0], cc[-1], cc[:, 0], cc[:, -1]])) - {0}
    bg = np.isin(cc, list(edge)); lab[bg] = list(PAL).index(CARD)
    return lab, bg


def polys(mask, sx, sz):
    cs, hier = cv2.findContours(mask.astype(np.uint8), cv2.RETR_CCOMP, cv2.CHAIN_APPROX_NONE)
    out = []
    if hier is None: return out
    for i, c in enumerate(cs):
        if hier[0][i][3] != -1 or len(c) < 4: continue
        holes = []; j = hier[0][i][2]
        while j != -1:
            if len(cs[j]) >= 4: holes.append(cs[j][:, 0, :])
            j = hier[0][j][0]
        p = Polygon(c[:, 0, :], holes).buffer(0)
        if p.area > 4: out.append(p)
    g = unary_union(out) if out else None
    if g is None: return None
    from shapely.affinity import affine_transform
    return affine_transform(g, [sx, 0, 0, -sz, CARD_X[0], CARD_Z[1]])     # pixel (col, row) -> viewer (X, z)


def main():
    lab, bg = labels(); H, Wd = lab.shape
    sx = (CARD_X[1] - CARD_X[0]) / Wd; sz = (CARD_Z[1] - CARD_Z[0]) / H
    card = sbox(CARD_X[0], CARD_Z[0], CARD_X[1], CARD_Z[1])
    geo, used = {}, None
    for k in [c for c in ('w', 'k', 'b', 'r', 'g') if c != CARD]:                      # priority order; each grows 0.15 mm so no gap is left between colours
        g = polys(lab == list(PAL).index(k), sx, sz)
        if g is None: continue
        g = g.buffer(0.15).simplify(0.05).intersection(card)
        if used is not None: g = g.difference(used)
        g = g.buffer(-0.2).buffer(0.2)                  # drop slivers thinner than a nozzle line
        geo[k] = g; used = g if used is None else unary_union([used, g])
    if False:                                            # BJ 2026-11-26: black outline round the green and the red brick (they sit on red)
        left = sbox(CARD_X[0], CARD_Z[0], BRICK_X, CARD_Z[1])
        rb = polys((lab == list(PAL).index('r')) & ~bg, sx, sz)
        br = unary_union([g_ for g_ in (rb, geo.get('g')) if g_ is not None]).intersection(left)
        br = unary_union([p_ for p_ in (br.geoms if hasattr(br, 'geoms') else [br]) if p_.geom_type == 'Polygon' and p_.area > 30])
        ring = br.buffer(OUTLINE).difference(br).difference(unary_union([geo[c] for c in geo if c != 'k'])).intersection(card)
        geo['k'] = unary_union([geo['k'], ring]).buffer(0); used = unary_union([used, ring])
    # BJ 2026-11-30: replace the traced left bricks with clean vector bricks (black lines between faces)
    VB_X = -207.0                                       # everything left of this viewer X is redrawn (the black brick starts at ~-204)
    zone = sbox(CARD_X[0], CARD_Z[0], VB_X, CARD_Z[1])
    for k in list(geo): geo[k] = geo[k].difference(zone)
    geo.pop('g', None)                                  # all green belongs to the bricks (drops the shadow specks)
    for c, q in vector_bricks():
        outer = q.buffer(0.8, join_style=1)
        for k in list(geo):
            if k != 'k': geo[k] = geo[k].difference(outer)
        geo['k'] = unary_union([geo.get('k', outer), outer])
        inner = q.buffer(-0.4, join_style=1)
        if not inner.is_empty:
            geo['k'] = geo['k'].difference(inner)
            geo[c] = unary_union([geo.get(c, inner), inner])
    for k in list(geo): geo[k] = geo[k].intersection(card).buffer(0)
    used = unary_union(list(geo.values()))
    geo[CARD] = card.difference(used)
    prn = HERE / 'print'; info = {}
    for f in prn.glob('110_tile_F_c*_r3_ink*_PRINT_1.stl'): f.unlink()
    meshes_prev = []
    for ci, (x0, x1) in enumerate(COLS_F):
        xc = (x0 + x1) / 2; zc = (ROW_Z[0] + ROW_Z[1]) / 2
        col = sbox(-x1, 0, -x0, 1000)                    # viewer X = -x
        kept = {}
        for k, g in geo.items():
            if k == CARD: continue
            part = g.intersection(col)
            ps = [p for p in (part.geoms if hasattr(part, 'geoms') else [part]) if p.geom_type == 'Polygon' and p.area > 0.3]
            if ps and sum(p.area for p in ps) >= 20: kept[k] = unary_union(ps)       # crumbs stay the card colour
        if 'g' in kept and 'w' in kept:                  # 4 AMS slots: on the tile with green, each highlight takes the colour around it
            for wp in (kept['w'].geoms if hasattr(kept['w'], 'geoms') else [kept['w']]):
                best = max((c for c in kept if c != 'w'), key=lambda c: kept[c].intersection(wp.buffer(0.4)).area)
                kept[best] = unary_union([kept[best], wp.buffer(0.02)])
            del kept['w']
        kept[CARD] = card.intersection(col).difference(unary_union(list(kept.values())).buffer(0)) if kept else card.intersection(col)
        thin = [kept[c] for c in kept if c != CARD and COLOUR_T.get(c, COLOUR_T_DEFAULT) < INK_T]
        back = None                                                  # under the 2-layer colours: red from their top to the pocket floor
        if thin:                                                     # (grown 0.02 so colours touching at a point don't pinch the mesh)
            back = unary_union(thin).buffer(0.02, join_style=2).intersection(card.intersection(col))
            thick = [kept[c] for c in kept if c != CARD and COLOUR_T.get(c, COLOUR_T_DEFAULT) >= INK_T]
            if thick: back = back.difference(unary_union(thick))
            back = back.buffer(0)
        if back is not None: kept['f'] = back                         # inkf: red backfill part (AMS slot 1, same as the tile)
        for k, part in kept.items():
            ps = [p for p in (part.geoms if hasattr(part, 'geoms') else [part]) if p.geom_type == 'Polygon' and p.area > 0.3]
            if not ps: continue
            t = INK_T - COLOUR_T_DEFAULT if k == 'f' else INK_T if k == CARD else COLOUR_T.get(k, COLOUR_T_DEFAULT)
            layers = [(p, t, 0.0) for p in ps]
            if k == 'f':
                layers = [(p, INK_T - COLOUR_T_DEFAULT, COLOUR_T_DEFAULT) for p in ps]
            ms = []
            for p, h, z0 in layers:
                m = trimesh.creation.extrude_polygon(p, h)
                v = m.vertices.copy(); v[:, 0] = -v[:, 0] - xc; v[:, 1] = v[:, 1] - zc; v[:, 2] += z0   # viewer (X, z) -> the tile's bed frame (x - xc, z - zc)
                m.vertices = v; m.invert(); ms.append(m)                                    # mirrored in x: flip the winding back
            m = trimesh.util.concatenate(ms)
            m.export(prn / f'110_tile_F_c{ci + 1}_r3_ink{k}_PRINT_1.stl')
            info[f'c{ci + 1}_{k}'] = dict(bodies=len(ps), area_mm2=round(sum(p.area for p in ps)), layers=round(t / 0.2))
            meshes_prev.append((k, part))
    (HERE / 'logo_inks.json').write_text(json.dumps(dict(card_X=CARD_X, card_z=CARD_Z, ink_t=INK_T, colour_t=COLOUR_T, colour_t_default=COLOUR_T_DEFAULT, source=SRC.name, parts=info), indent=1))
    # flat preview of what prints (viewer's view), tile seams as thin lines
    S = 3.0; W_, H_ = int(672 * S), int((ROW_Z[1] - ROW_Z[0]) * S)
    img = np.full((H_, W_, 3), (201, 26, 9), np.uint8)
    for k, part in meshes_prev:
        for p in (part.geoms if hasattr(part, 'geoms') else [part]):
            if p.geom_type != 'Polygon': continue
            ext = np.array([[(x + 336) * S, (ROW_Z[1] - z) * S] for x, z in p.exterior.coords], np.int32)
            cv2.fillPoly(img, [ext], RGB[k])
            for h in p.interiors:
                pass
    # holes: repaint in priority order instead (white first, then colours)
    img[:] = (201, 26, 9)
    for k in [CARD] + [c for c in ('k', 'r', 'g', 'b', 'w') if c != CARD]:   # (inkf is hidden behind the colours)
        for kk, part in meshes_prev:
            if kk != k: continue
            for p in (part.geoms if hasattr(part, 'geoms') else [part]):
                if p.geom_type != 'Polygon': continue
                rings = [p.exterior] + list(p.interiors)
                cv2.fillPoly(img, [np.array([[(x + 336) * S, (ROW_Z[1] - z) * S] for x, z in r.coords], np.int32) for r in rings], RGB[k])
    for xs in (-180, 0, 180):
        cv2.line(img, (int((xs + 336) * S), 0), (int((xs + 336) * S), H_), (120, 12, 5), 2)
    Image.fromarray(img).save(HERE / 'logo_preview.png')
    print(json.dumps(info))


if __name__ == '__main__':
    main()
