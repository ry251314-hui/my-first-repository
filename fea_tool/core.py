# -*- coding: utf-8 -*-
"""通用线弹性静力 FEA 引擎（C3D4 四面体）。
所有几何/材料/载荷参数由外部传入，不硬编码任何零件坐标。
依赖：gmsh, meshio, numpy, scipy, matplotlib。
"""
import os, time, re
import numpy as np
import gmsh
import meshio
import scipy.sparse as sp
import scipy.sparse.linalg as spla
from scipy.spatial import cKDTree

G_ACC = 9810.0  # mm/s^2 = 1g

# STEP 里 DRAUGHTING_PRE_DEFINED_COLOUR 名称 -> 近似 RGB（CATIA 显示用）
_PREDEF_RGB = {
    'red': (1.0, 0.0, 0.0), 'green': (0.0, 0.5, 0.0), 'blue': (0.0, 0.0, 1.0),
    'yellow': (1.0, 1.0, 0.0), 'magenta': (1.0, 0.0, 1.0), 'cyan': (0.0, 1.0, 1.0),
    'white': (1.0, 1.0, 1.0), 'black': (0.0, 0.0, 0.0),
}
# gmsh 读 AP214 颜色常失败，退回这个"纯蓝"默认值；遇到它就用 STEP 真实色覆盖
_GMSH_DEFAULT_BLUE = (0.0, 0.0, 1.0)


def parse_step_colors(step_path):
    """直接从 STEP 文本解析 COLOUR_RGB / 预定义颜色，返回 (代表色RGB, 颜色统计)。

    CATIA 导出的 AP214 STEP 里颜色写在 COLOUR_RGB / DRAUGHTING_PRE_DEFINED_COLOUR，
    gmsh 对它们的支持不稳定，常整体退回纯蓝。这里取出现最多的非默认色作为整件基色，
    供三维预览还原 CATIA 着色外观。
    """
    try:
        s = open(step_path, encoding='utf-8', errors='ignore').read()
    except Exception:
        return None, {}
    rgb = {}
    for m in re.finditer(r'#(\d+)=COLOUR_RGB\([^,]+,([\d.eE+-]+),([\d.eE+-]+),([\d.eE+-]+)\)', s):
        rgb[m.group(1)] = tuple(float(x) for x in m.groups()[1:4])
    pre = {}
    for m in re.finditer(r'#(\d+)=DRAUGHTING_PRE_DEFINED_COLOUR\(\s*\x27?([A-Za-z]+)\x27?\s*\)', s):
        name = m.group(2).lower()
        if name in _PREDEF_RGB:
            pre[m.group(1)] = _PREDEF_RGB[name]
    stat = {}
    for c in list(rgb.values()) + list(pre.values()):
        key = tuple(round(v, 3) for v in c)
        stat[key] = stat.get(key, 0) + 1
    # 取出现次数最多的颜色作为代表色；优先非纯蓝
    if not stat:
        return None, {}
    rep = max(stat.items(), key=lambda kv: kv[1])[0]
    non_blue = [(c, n) for c, n in stat.items() if not np.allclose(c, _GMSH_DEFAULT_BLUE)]
    if non_blue:
        rep = max(non_blue, key=lambda kv: kv[1])[0]
    return tuple(rep), stat


# ---------------- 几何探测 ----------------
def probe_step(step_path, min_area=500.0, fuse=True):
    """导入 STEP，返回可选择的候选面列表和几何推荐。

    返回 dict:
      solids, faces, bbox,
      suggest_fixed/suggest_load: 按本部件装配约定的推荐面 tag
    面按面积降序，取法向为包围盒最薄方向。
    """
    step_color, _ = parse_step_colors(step_path)
    gmsh.initialize(interruptible=False)
    gmsh.option.setNumber('General.Terminal', 0)
    gmsh.merge(step_path)
    ents = gmsh.model.getEntities(3)
    nsolids = len(ents)
    if fuse and len(ents) > 1:
        out, map_ = gmsh.model.occ.fragment(ents, ents)
        gmsh.model.occ.removeAllDuplicates()
        gmsh.model.occ.synchronize()
        ents = gmsh.model.getEntities(3)

    bboxes = [gmsh.model.getBoundingBox(3, t) for _, t in ents]
    lo = np.array([min(b[0] for b in bboxes), min(b[1] for b in bboxes), min(b[2] for b in bboxes)])
    hi = np.array([max(b[3] for b in bboxes), max(b[4] for b in bboxes), max(b[5] for b in bboxes)])
    span = hi - lo
    tol = np.maximum(0.5, span*1e-4)

    # 生成仅表面的三角网格，供 GUI 三维预览与点选面使用；同时读取 STEP 面颜色。
    gmsh.option.setNumber('Mesh.MeshSizeMax', 12.0)
    gmsh.model.mesh.generate(2)
    node_tags, node_coords, _ = gmsh.model.mesh.getNodes()
    node_index = {int(t): i for i, t in enumerate(node_tags)}
    preview_points = np.asarray(node_coords, dtype=float).reshape(-1, 3)
    preview_tris, preview_colors, preview_tags = [], [], []

    faces = []
    for dim, tag in gmsh.model.getEntities(2):
        x0, y0, z0, x1, y1, z1 = gmsh.model.getBoundingBox(2, tag)
        sx, sy, sz = x1-x0, y1-y0, z1-z0
        dims = [sx, sy, sz]
        axis = int(np.argmin(dims))          # 最薄方向 = 法向
        normal = [0.0, 0.0, 0.0]
        normal[axis] = 1.0
        big = sorted(dims, reverse=True)
        area = big[0]*big[1]
        center = np.array([(x0+x1)/2, (y0+y1)/2, (z0+z1)/2])
        n_edges = len(gmsh.model.getBoundary([(2, tag)], oriented=False, recursive=False))
        try:
            c = gmsh.model.getColor(2, tag)
            raw = tuple(float(v) for v in c[:3])
            # gmsh getColor 返回 0~255；统一到 0~1
            c_gmsh = tuple(v/255.0 if v > 1.5 else v for v in raw)
        except Exception:
            c_gmsh = (0.78, 0.78, 1.0)
        # gmsh 读 AP214 颜色常退回纯蓝默认值；若如此，用 STEP 文件里解析出的真实色
        c_real = step_color if (step_color and np.allclose(c_gmsh, _GMSH_DEFAULT_BLUE)) else c_gmsh
        c255 = tuple(int(round(v*255)) for v in c_real)
        c01 = tuple(float(v) for v in c_real)

        etypes, etags, ngroups = gmsh.model.mesh.getElements(2, tag)
        for etype, etag_list, nlist in zip(etypes, etags, ngroups):
            if etype != 2:  # 只取三角形
                continue
            arr = np.asarray(nlist, dtype=int).reshape(-1, 3)
            for tri in arr:
                idx = [node_index.get(int(t)) for t in tri]
                if any(i is None for i in idx):
                    continue
                preview_tris.append(idx)
                preview_colors.append(c01)
                preview_tags.append(tag)

        # 太小或不够"平"的面不进入候选列表，但仍保留在三维预览里
        if area < min_area or dims[axis] > 0.6*max(big):
            continue
        extreme = None
        if abs(center[axis]-hi[axis]) <= tol[axis]:
            extreme = 'max'
        elif abs(center[axis]-lo[axis]) <= tol[axis]:
            extreme = 'min'
        faces.append(dict(tag=tag, area=area,
                          cx=center[0], cy=center[1], cz=center[2],
                          nx=normal[0], ny=normal[1], nz=normal[2],
                          normal_axis='XYZ'[axis], extreme=extreme,
                          n_edges=n_edges, color255=c255, color=c01,
                          sx=sx, sy=sy, sz=sz))
    faces.sort(key=lambda f: -f['area'])

    # 本部件装配约定：
    #   固定面 = X 法向的 RB 圆形法兰外端面（孔/边界最多，tag196）
    #   加载面 = Z 最大端的抓手安装圆盘（tag301）
    # 若模型不同则退化为"两个不同轴向的最大外端面"，仅作推荐，用户仍可手动改。
    def pick_all(axis, side, min_area_frac=0.05):
        cands = [f for f in faces if f['normal_axis'] == axis and f['extreme'] == side]
        if not cands:
            return []
        amax = max(f['area'] for f in cands)
        return [f['tag'] for f in cands if f['area'] >= amax*min_area_frac]

    xfaces = [f for f in faces if f['normal_axis'] == 'X']
    if xfaces:
        amax_x = max(f['area'] for f in xfaces)
        big_x = [f for f in xfaces if f['area'] >= amax_x*0.2]
        fixed_face = max(big_x, key=lambda f: (f['n_edges'], f['area']))
        suggest_fixed = [fixed_face['tag']]
    else:
        suggest_fixed = []
    suggest_load = pick_all('Z', 'max')
    if not suggest_fixed or not suggest_load or set(suggest_fixed) & set(suggest_load):
        ext = [f for f in faces if f['extreme']]
        ext.sort(key=lambda f: -f['area'])
        suggest_fixed = [ext[0]['tag']] if ext else ([faces[0]['tag']] if faces else [])
        suggest_load = []
        for f in ext[1:]:
            if f['normal_axis'] != ext[0]['normal_axis']:
                suggest_load = [f['tag']]
                break
        if not suggest_load and len(ext) > 1:
            suggest_load = [ext[1]['tag']]

    # 几何边（STEP 线框）：供三维视图显示线框、像 CATIA 一样点选边线作焊缝豁免。
    # 只取几何 1D 实体上的网格段，不取三角面内部边，数量可控且与几何边一一对应。
    preview_edges, preview_edge_tags = [], []
    for _dim, etag in gmsh.model.getEntities(1):
        etypes, _etags, ngroups = gmsh.model.mesh.getElements(1, etag)
        for etype, nlist in zip(etypes, ngroups):
            if etype != 1:
                continue
            arr = np.asarray(nlist, dtype=int).reshape(-1, 2)
            for n1, n2 in arr:
                i1 = node_index.get(int(n1))
                i2 = node_index.get(int(n2))
                if i1 is None or i2 is None or i1 == i2:
                    continue
                preview_edges.append([i1, i2])
                preview_edge_tags.append(etag)

    gmsh.finalize()
    return dict(solids=nsolids, faces=faces,
                bbox=dict(lo=lo.tolist(), hi=hi.tolist()),
                suggest_fixed=suggest_fixed, suggest_load=suggest_load,
                preview=dict(points=preview_points,
                             tris=np.asarray(preview_tris, dtype=int),
                             colors=np.asarray(preview_colors, dtype=float),
                             tags=np.asarray(preview_tags, dtype=int),
                             edges=np.asarray(preview_edges, dtype=int).reshape(-1, 2),
                             edge_tags=np.asarray(preview_edge_tags, dtype=int)))


def faces_by_color(info, rgb, tol=60.0):
    """按 STEP 面颜色筛选候选面 tag。rgb 为 0~255 的三元组。"""
    rgb = np.asarray(rgb, dtype=float)
    return [f['tag'] for f in info.get('faces', [])
            if np.linalg.norm(np.asarray(f['color255'], dtype=float)-rgb) <= tol]


# ---------------- 网格生成 ----------------
def gen_mesh(step_path, out_msh, mesh_size, fixed_tags, load_tags, fuse=True, progress=lambda s: None):
    """划分四面体网格，把 fixed_tags 标记为物理组10(RB固定)，load_tags 标记11(载荷面)。"""
    t0 = time.time()
    gmsh.initialize(interruptible=False)
    gmsh.option.setNumber('General.Terminal', 0)
    gmsh.option.setNumber('General.NumThreads', 0)
    gmsh.merge(step_path)
    ents = gmsh.model.getEntities(3)
    progress('导入 STEP：%d 个实体' % len(ents))
    if fuse and len(ents) > 1:
        gmsh.model.occ.fragment(ents, ents)
        gmsh.model.occ.removeAllDuplicates()
        gmsh.model.occ.synchronize()
        ents = gmsh.model.getEntities(3)
        progress('刚接合并后：%d 个实体' % len(ents))

    # 校验 tag 仍存在
    valid = {t for _, t in gmsh.model.getEntities(2)}
    fb = [t for t in fixed_tags if t in valid]
    lb = [t for t in load_tags if t in valid]
    if not fb:
        raise ValueError('固定面 tag 无效：%s' % fixed_tags)
    if not lb:
        raise ValueError('载荷面 tag 无效：%s' % load_tags)

    gmsh.model.addPhysicalGroup(3, [e[1] for e in ents], 1, 'body')
    gmsh.model.addPhysicalGroup(2, fb, 10, 'RB_fixed')
    gmsh.model.addPhysicalGroup(2, lb, 11, 'load_face')

    gmsh.option.setNumber('Mesh.MeshSizeMax', mesh_size)
    gmsh.option.setNumber('Mesh.MeshSizeMin', mesh_size*0.4)
    gmsh.option.setNumber('Mesh.Algorithm', 1)
    gmsh.option.setNumber('Mesh.Algorithm3D', 4)
    gmsh.option.setNumber('Mesh.Optimize', 1)
    gmsh.option.setNumber('Mesh.OptimizeNetgen', 0)
    progress('正在划分网格（目标尺寸 %g mm）…' % mesh_size)
    gmsh.model.mesh.generate(3)
    gmsh.write(out_msh)
    ne = gmsh.model.mesh.getElements(3)
    nnode = len(gmsh.model.mesh.getNodes()[0])
    progress('网格完成：%d 节点 / %d 单元，耗时 %.1fs' % (nnode, len(ne[1][0]), time.time()-t0))
    gmsh.finalize()
    return dict(nnodes=nnode, nelems=len(ne[1][0]))


# ---------------- 材料与本构 ----------------
def make_D(E, NU):
    G = E/(2*(1+NU))
    LAM = E*NU/((1+NU)*(1-2*NU))
    D = np.zeros((6, 6))
    D[:3, :3] = LAM
    for i in range(3):
        D[i, i] += 2*G
    for i in range(3, 6):
        D[i, i] = G
    return D


def element_stiffness(nodes, D):
    x = nodes
    B = np.array([[1, x[0, 0], x[0, 1], x[0, 2]],
                  [1, x[1, 0], x[1, 1], x[1, 2]],
                  [1, x[2, 0], x[2, 1], x[2, 2]],
                  [1, x[3, 0], x[3, 1], x[3, 2]]])
    det = np.linalg.det(B)
    invB = np.linalg.inv(B)
    grad = invB[1:4, :]
    b, c, d = grad[0], grad[1], grad[2]
    Bm = np.zeros((6, 12))
    Bm[0, 0::3] = b; Bm[1, 1::3] = c; Bm[2, 2::3] = d
    Bm[3, 0::3] = c; Bm[3, 1::3] = b
    Bm[4, 1::3] = d; Bm[4, 2::3] = c
    Bm[5, 0::3] = d; Bm[5, 2::3] = b
    V = abs(det)/6.0
    return V*(Bm.T @ D @ Bm), V, Bm


# ---------------- 求解 ----------------
def solve_case(g_level, gdir, params, tet_data, points, nnodes, fixed_nodes, load_nodes, load_area):
    """单工况求解。返回 u(位移向量), vm(单元 von Mises), Vtot, rm(体积推算质量)。"""
    E = params['E']; NU = params['NU']; RHO = params['rho']  # kg/mm^3
    M_ARM = params['mass_arm']      # kg，焊接件自重（0=按体积算）
    M_LOAD = params['mass_load']    # kg，外加载荷质量
    D = params['D']
    F = np.zeros(3*nnodes)

    Vtot = sum(v for _, v, _, _ in tet_data)
    rho_mass = RHO*Vtot
    if M_ARM > 0:
        mass_scale = M_ARM/rho_mass if rho_mass > 0 else 1.0
    else:
        mass_scale = 1.0  # 用户填0则按体积密度算
    gdir = np.asarray(gdir, dtype=float)
    gdir = gdir/np.linalg.norm(gdir)

    # 自重惯性（体力）
    fe_mag = RHO*mass_scale*(g_level*G_ACC)/1000.0  # N per unit volume /4 per node
    fv = fe_mag*gdir
    for nodes, vol, _, _ in tet_data:
        f = fv*vol/4.0
        for n in nodes:
            F[3*n:3*n+3] += f

    # 外载（面力，按面积权重均布）
    Fg_total = M_LOAD*g_level*G_ACC/1000.0  # N
    aw = load_area.copy()
    s = aw.sum()
    aw = aw/s if s > 0 else np.ones(len(load_nodes))/len(load_nodes)
    for n, w in zip(load_nodes, aw):
        F[3*n:3*n+3] += Fg_total*w*gdir

    # 组装总体刚度（COO -> CSR）
    rows, cols, vals = [], [], []
    for nodes, vol, Bm, Ke in tet_data:
        dofs = np.array([3*n for n in nodes])
        idx = (dofs[:, None] + np.arange(3)[None, :]).ravel()
        rr, cc = np.meshgrid(idx, idx, indexing='ij')
        rows.append(rr.ravel()); cols.append(cc.ravel()); vals.append(Ke.ravel())
    K = sp.coo_matrix((np.concatenate(vals),
                       (np.concatenate(rows), np.concatenate(cols))),
                      shape=(3*nnodes, 3*nnodes)).tocsr()

    # 约束：固定面节点全自由度 = 0
    fixed_dofs = []
    for n in fixed_nodes:
        fixed_dofs.extend([3*n, 3*n+1, 3*n+2])
    fixed_dofs = np.array(fixed_dofs, dtype=int)
    free = np.ones(3*nnodes, dtype=bool)
    free[fixed_dofs] = False
    free_idx = np.where(free)[0]

    # 求解 Kff u = Ff
    Kff = K[free_idx][:, free_idx].tocsc()
    rhs = F[free_idx]
    u = np.zeros(3*nnodes)
    u[free_idx] = spla.spsolve(Kff, rhs)

    # 单元应力
    vm = np.zeros(len(tet_data))
    sig_all = np.zeros((len(tet_data), 6))
    for i, (nodes, vol, Bm, _) in enumerate(tet_data):
        ue = np.zeros(12)
        for j, n in enumerate(nodes):
            ue[3*j:3*j+3] = u[3*n:3*n+3]
        sig = params['D'] @ (Bm @ ue)
        sig_all[i] = sig
        s11, s22, s33, s12, s23, s13 = sig
        vm[i] = np.sqrt(0.5*((s11-s22)**2+(s22-s33)**2+(s33-s11)**2)
                        + 3*(s12**2+s23**2+s13**2))
    return u, vm, Vtot, rho_mass


# ---------------- 网格误差估计（Global Error Rate，对标 CATIA GPS） ----------------
def compute_error_rate(u, tet_data, points, D, fixed_nodes=None, standoff=15.0,
                       weld_excluded=None):
    """Zienkiewicz-Zhu 型 Global Error Rate（应变能范数相对误差，%）。

    与 CATIA GPS 的 "Global Error Rate (%)" 传感器同口径：
      eta = sqrt( ∫(σ*-σ):D⁻¹:(σ*-σ) dV / ( ∫σ:D⁻¹:σ dV + ∫(σ*-σ):D⁻¹:(σ*-σ) dV ) ) × 100%
    σ* 为节点体积加权平均应力回插的光滑场；σ 为单元常应力。
    网格越粗误差越大，越细越小 —— 与网格尺寸直接挂钩。
    fixed_nodes/standoff 用于排除固定端奇异区，避免奇异点抬高整体误差。
    返回 dict(rate, rate_raw, energy, err_energy, nexcluded)。
    """
    Dinv = np.linalg.inv(D)
    ne = len(tet_data)
    sig = np.empty((ne, 6)); V = np.empty(ne); nodes4 = np.empty((ne, 4), dtype=int)
    for i, (nodes, vol, Bm, _) in enumerate(tet_data):
        ue = np.empty(12)
        for j, n in enumerate(nodes):
            ue[3*j:3*j+3] = u[3*n:3*n+3]
        sig[i] = D @ (Bm @ ue)
        V[i] = vol
        nodes4[i] = nodes
    nn = len(points)
    acc = np.zeros((nn, 6)); w = np.zeros(nn)
    for i in range(ne):
        vol = V[i]
        for n in nodes4[i]:
            acc[n] += sig[i]*vol
            w[n] += vol
    snode = acc / np.maximum(w[:, None], 1e-30)
    sstar = snode[nodes4].mean(axis=1)          # 单元 4 节点平均 = 光滑应力
    de = sstar - sig
    es = np.einsum('ij,jk,ik->i', sig, Dinv, sig) * V
    ee = np.einsum('ij,jk,ik->i', de, Dinv, de) * V
    mask = np.ones(ne, dtype=bool)
    nex = 0
    if fixed_nodes is not None and len(fixed_nodes) > 0:
        from scipy.spatial import cKDTree
        cen = points[nodes4].mean(axis=1)
        dmin = cKDTree(points[np.asarray(fixed_nodes)]).query(cen)[0]
        mask = dmin > standoff
        nex = int((~mask).sum())
    if weld_excluded is not None and len(weld_excluded) == ne:
        mask &= ~np.asarray(weld_excluded, dtype=bool)
    U = float(es[mask].sum()); ERR = float(ee[mask].sum())
    rate = np.sqrt(ERR/(U+ERR))*100 if (U+ERR) > 0 else 0.0
    rate_raw = np.sqrt(ERR/U)*100 if U > 0 else 0.0
    return dict(rate=float(rate), rate_raw=float(rate_raw),
                energy=U, err_energy=ERR, nexcluded=nex,
                rate_all=float(np.sqrt(ee.sum()/(es.sum()+ee.sum()))*100)
                if (es.sum()+ee.sum()) > 0 else 0.0)


# ---------------- 读取网格 ----------------
def load_mesh(msh_path, standoff=15.0, fixed_x=None, weld_zones=None, weld_lines=None):
    """读取 msh，返回求解所需数据结构。
    standoff: 自动按"到固定面节点的最短距离"排除固定端奇异区（mm）。
    fixed_x: 兼容旧版，若显式给出则改用坐标平面距离。
    weld_zones: 焊缝豁免区列表 [(x,y,z,r), ...]，球心坐标+半径(mm)。
    weld_lines: 焊缝豁免线段列表 [(x1,y1,z1,x2,y2,z2,r), ...]，胶囊形豁免带。
               焊缝处几何尖角/未建模焊趾会产生虚假应力奇异，实际已补焊填平，
               这些区域的单元从工程应力判定中剔除。
    """
    m = meshio.read(msh_path)
    points = np.asarray(m.points)
    nnodes = len(points)
    tetra = np.vstack([c.data for c in m.cells if c.type == 'tetra'])
    phys = m.cell_data_dict['gmsh:physical']

    fixed_nodes = set(); load_nodes = set()
    fixed_area = np.zeros(nnodes); load_area = np.zeros(nnodes)
    offset = 0
    ptri = phys.get('triangle')
    for c in m.cells:
        if c.type != 'triangle':
            continue
        nblk = len(c.data)
        if ptri is not None:
            tags = ptri[offset:offset+nblk]
        else:
            tags = [0]*nblk
        for tri, t in zip(c.data, tags):
            p0, p1, p2 = points[tri[0]], points[tri[1]], points[tri[2]]
            area = np.linalg.norm(np.cross(p1-p0, p2-p0))/2
            if t == 10:
                for nd in tri:
                    fixed_nodes.add(nd); fixed_area[nd] += area/3
            elif t == 11:
                for nd in tri:
                    load_nodes.add(nd); load_area[nd] += area/3
        offset += nblk
    if not fixed_nodes:
        raise ValueError('网格中没有物理组10(固定面)节点')
    if not load_nodes:
        raise ValueError('网格中没有物理组11(载荷面)节点')

    tet_data = []
    D = None  # 由外部传入，这里先占位；实际在 run() 里构造
    for t in tetra:
        nodes = np.array(t, dtype=int)
        # 体积与 Bm 与材料无关，先用占位 D=单位阵求 Bm/Ke 的体积部分
        nodes_xyz = points[nodes]
        B = np.array([[1, *nodes_xyz[0]], [1, *nodes_xyz[1]],
                      [1, *nodes_xyz[2]], [1, *nodes_xyz[3]]])
        det = np.linalg.det(B)
        invB = np.linalg.inv(B)
        grad = invB[1:4, :]
        b, c, d = grad[0], grad[1], grad[2]
        Bm = np.zeros((6, 12))
        Bm[0, 0::3] = b; Bm[1, 1::3] = c; Bm[2, 2::3] = d
        Bm[3, 0::3] = c; Bm[3, 1::3] = b
        Bm[4, 1::3] = d; Bm[4, 2::3] = c
        Bm[5, 0::3] = d; Bm[5, 2::3] = b
        V = abs(det)/6.0
        tet_data.append((nodes, V, Bm, None))

    # 工程应力掩膜：排除固定端奇异区。
    # 默认用 cKDTree 计算单元中心到"固定面节点"的最短距离，适用于任意法向的固定面。
    cen = points[tetra].mean(axis=1)
    fixed_nodes_arr = np.array(sorted(fixed_nodes), dtype=int)
    load_nodes_arr = np.array(sorted(load_nodes), dtype=int)
    if fixed_x is not None:
        # 兼容旧参数：按 X 坐标平面排除（仅适用于 X 法向固定面）
        dmin = np.abs(cen[:, 0]-fixed_x)
    else:
        dmin, _ = cKDTree(points[fixed_nodes_arr]).query(cen, k=1)
    mask = dmin > standoff

    # 焊缝豁免区：剔除焊缝几何奇异单元（实际已补焊，局部高应力为数值假象）
    weld_excluded = np.zeros(len(mask), dtype=bool)
    if weld_zones:
        for zone in weld_zones:
            c = np.asarray(zone[:3], dtype=float)
            r = float(zone[3])
            if r <= 0:
                continue
            weld_excluded |= (np.linalg.norm(cen - c, axis=1) <= r)
    # 焊缝豁免线：点到线段距离 <= r 的单元剔除，等效胶囊形豁免带
    if weld_lines:
        for line in weld_lines:
            a = np.asarray(line[:3], dtype=float)
            b = np.asarray(line[3:6], dtype=float)
            r = float(line[6])
            if r <= 0:
                continue
            ab = b - a
            l2 = float(np.dot(ab, ab))
            if l2 <= 1e-12:
                tt = np.zeros(len(cen))
            else:
                tt = np.clip(((cen - a) @ ab) / l2, 0.0, 1.0)
            closest = a + tt[:, None] * ab
            weld_excluded |= (np.linalg.norm(cen - closest, axis=1) <= r)
    if weld_zones or weld_lines:
        mask &= ~weld_excluded

    _, _load_dmin = cKDTree(points[load_nodes_arr]).query(cen, k=1)
    if mask.sum() < len(mask)*0.05:
        mask = np.ones(len(mask), dtype=bool)

    return dict(points=points, tetra=tetra, nnodes=nnodes,
                fixed_nodes=fixed_nodes_arr, load_nodes=load_nodes_arr,
                load_area=load_area[load_nodes_arr],
                tet_data=tet_data, mask=mask, fixed_dist=dmin,
                weld_excluded=weld_excluded)


# ---------------- 一键运行 ----------------
def run_analysis(cfg, progress=lambda s: None):
    """cfg 为 dict，包含：
    step_path, out_dir, mesh_size, fixed_tags, load_tags,
    E, NU, rho, mass_arm, mass_load,
    directions=[(name,[nx,ny,nz]),...], g_levels=[2,3],
    allow_stress, allow_disp, fixed_x(可选), fuse(可选)
    返回 results 列表 + 每个工况的 npz 路径。
    """
    os.makedirs(cfg['out_dir'], exist_ok=True)
    msh = os.path.join(cfg['out_dir'], 'mesh.msh')
    minfo = gen_mesh(cfg['step_path'], msh, cfg['mesh_size'],
                     cfg['fixed_tags'], cfg['load_tags'],
                     fuse=cfg.get('fuse', True), progress=progress)

    progress('读取网格数据…')
    weld_zones = cfg.get('weld_zones', [])
    weld_lines = cfg.get('weld_lines', [])
    mesh = load_mesh(msh, standoff=cfg.get('standoff', 15.0),
                     fixed_x=cfg.get('fixed_x'), weld_zones=weld_zones,
                     weld_lines=weld_lines)

    params = dict(E=cfg['E'], NU=cfg['NU'], rho=cfg['rho'],
                  mass_arm=cfg['mass_arm'], mass_load=cfg['mass_load'])
    params['D'] = make_D(cfg['E'], cfg['NU'])

    # 预计算每单元 Ke（与材料有关）
    t0 = time.time()
    tet_data = mesh['tet_data']
    ke_list = []
    for nodes, vol, Bm, _ in tet_data:
        Ke = vol*(Bm.T @ params['D'] @ Bm)
        ke_list.append((nodes, vol, Bm, Ke))
    progress('单元刚度预计算完成（%d 单元，%.1fs）' % (len(ke_list), time.time()-t0))

    results = []
    total = len(cfg['directions'])*len(cfg['g_levels'])
    done = 0
    for name, gdir in cfg['directions']:
        for g in cfg['g_levels']:
            done += 1
            progress('求解 %s / %dg（%d/%d）…' % (name, g, done, total))
            u, vm, Vtot, rm = solve_case(g, gdir, params, ke_list,
                                         mesh['points'], mesh['nnodes'],
                                         mesh['fixed_nodes'], mesh['load_nodes'],
                                         mesh['load_area'])
            # 网格误差估计（对标 CATIA Global Error Rate）
            er = compute_error_rate(u, ke_list, mesh['points'], params['D'],
                                    mesh['fixed_nodes'], cfg.get('standoff', 15.0),
                                    mesh.get('weld_excluded'))
            err_limit = cfg.get('error_limit', 20.0)
            U = u.reshape(-1, 3)
            umag = np.linalg.norm(U, axis=1)
            peak = float(vm.max())
            eng = float(vm[mesh['mask']].max())
            umax = float(umag.max())
            tag = '%s_g%g' % (name, g)
            npz = os.path.join(cfg['out_dir'], 'res_%s.npz' % tag)
            np.savez(npz, u=u, vm=vm, eng=eng, mask=mesh['mask'], sig=None,
                     tetra=mesh['tetra'], points=mesh['points'], gdir=np.asarray(gdir),
                     error_rate=er['rate'])
            results.append(dict(name=name, g=g, tag=tag, npz=npz,
                                peak=peak, eng=eng, umax=umax,
                                error_rate=er['rate'], error_all=er['rate_all'],
                                sf_peak=cfg['allow_stress']/peak if peak > 0 else 0,
                                sf_eng=cfg['allow_stress']/eng if eng > 0 else 0,
                                ok_stress=eng <= cfg['allow_stress'],
                                ok_disp=umax <= cfg['allow_disp'],
                                ok_error=er['rate'] <= err_limit))
    meta = dict(nnodes=minfo['nnodes'], nelems=minfo['nelems'],
                volume_mm3=float(Vtot), derived_mass=float(rm),
                standoff=float(cfg.get('standoff', 15.0)),
                excluded_elems=int((~mesh['mask']).sum()),
                excluded_ratio=float(1-mesh['mask'].mean()),
                fixed_tags=list(cfg['fixed_tags']), load_tags=list(cfg['load_tags']),
                mesh_size=float(cfg['mesh_size']),
                error_limit=float(cfg.get('error_limit', 20.0)),
                max_error=max((r['error_rate'] for r in results), default=0.0),
                grid_ok=all(r['ok_error'] for r in results),
                weld_zones=list(weld_zones),
                weld_lines=[list(x) for x in weld_lines],
                weld_excluded=int(mesh.get('weld_excluded', np.zeros(1, bool)).sum()))
    progress('全部工况求解完成')
    return results, meta, mesh
