# -*- coding: utf-8 -*-
"""后处理：网格图、应力/位移云图、HTML报告（图片内嵌）。"""
import os, base64, io, json
import numpy as np
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from mpl_toolkits.mplot3d.art3d import Poly3DCollection
from PIL import Image

plt.rcParams['font.sans-serif'] = ['SimHei', 'Microsoft YaHei']
plt.rcParams['axes.unicode_minus'] = False


def _outer_faces(tetra):
    """提取四面体网格的外表面。返回 faces(N,3), owner(N,) 对应单元索引。"""
    faces = {}
    for i, t in enumerate(tetra):
        a, b, c, d = t
        for f in ((a,b,c), (a,b,d), (a,c,d), (b,c,d)):
            key = tuple(sorted(f))
            if key in faces:
                faces[key][1] = -1  # 内部面
            else:
                faces[key] = [f, i]
    out_f, out_o = [], []
    for f, owner in faces.values():
        if owner >= 0:
            out_f.append(f); out_o.append(owner)
    return np.array(out_f), np.array(out_o)


def _setup_3d(ax, pts):
    x, y, z = pts[:, 0], pts[:, 1], pts[:, 2]
    span = max(np.ptp(x), np.ptp(y), np.ptp(z))
    mid = np.array([(x.min()+x.max())/2, (y.min()+y.max())/2, (z.min()+z.max())/2])
    ax.set_xlim(mid[0]-span*0.6, mid[0]+span*0.6)
    ax.set_ylim(mid[1]-span*0.6, mid[1]+span*0.6)
    ax.set_zlim(mid[2]-span*0.6, mid[2]+span*0.6)
    try:
        ax.set_box_aspect((np.ptp(x), np.ptp(y), np.ptp(z)))
    except Exception:
        pass
    ax.view_init(elev=22, azim=-58)
    ax.set_axis_off()


def plot_mesh(npz_path, out_png):
    d = np.load(npz_path)
    pts, tetra = d['points'], d['tetra']
    faces, _ = _outer_faces(tetra)
    fig = plt.figure(figsize=(7.5, 6))
    ax = fig.add_subplot(111, projection='3d')
    poly = [[pts[i] for i in f] for f in faces]
    pc = Poly3DCollection(poly, facecolors='#B8CCE4', edgecolors='#4A7EBB',
                          linewidths=0.12, alpha=0.96)
    ax.add_collection3d(pc)
    _setup_3d(ax, pts)
    plt.title('CAE 网格图（C3D4 四面体）', fontsize=13, pad=10)
    fig.savefig(out_png, dpi=125, bbox_inches='tight', facecolor='white')
    plt.close(fig)


def plot_contour(npz_path, out_png, kind='stress', scale=30.0, cmap='jet'):
    """kind='stress' 画单元 von Mises；kind='disp' 画节点合位移(放大scale倍)。"""
    d = np.load(npz_path)
    pts, tetra = d['points'], d['tetra']
    faces, owner = _outer_faces(tetra)

    if kind == 'stress':
        vals = d['vm']
        if 'mask' in d.files:
            # 固定端奇异区不着色，色标按工程应力最大值，避免奇异点干扰判读
            vals = np.where(d['mask'], d['vm'], np.nan)
        fvals = vals[owner]
        u = None
        title = 'von Mises 应力云图'
        label = '工程应力 (MPa)'
    else:
        U = d['u'].reshape(-1, 3)
        vals = np.linalg.norm(U, axis=1)
        fvals = np.array([vals[f].mean() for f in faces])
        u = U
        title = '变形云图（放大 %g 倍）' % scale
        label = '合位移 (mm)'

    finite = np.isfinite(fvals)
    if finite.any():
        vmin, vmax = float(fvals[finite].min()), float(fvals[finite].max())
    else:
        vmin, vmax = 0.0, 1e-6
    if kind == 'stress' and 'eng' in d.files:
        vmax = float(d['eng'])
    if vmax - vmin < 1e-12:
        vmax = vmin + 1e-6
    cmap_obj = plt.get_cmap(cmap).copy()
    cmap_obj.set_bad('#D9D9D9')
    norm = plt.Normalize(vmin=vmin, vmax=vmax)
    ppts = pts if u is None else pts + u*scale

    fig = plt.figure(figsize=(7.5, 6))
    ax = fig.add_subplot(111, projection='3d')
    poly = [[ppts[i] for i in f] for f in faces]
    cols = cmap_obj(norm(fvals))
    pc = Poly3DCollection(poly, facecolors=cols, edgecolors='none', alpha=0.95)
    ax.add_collection3d(pc)
    _setup_3d(ax, ppts)
    sm = plt.cm.ScalarMappable(cmap=cmap_obj, norm=norm)
    sm.set_array([])
    cb = fig.colorbar(sm, ax=ax, shrink=0.62, pad=0.04)
    cb.set_label(label, fontsize=11)
    cb.set_ticks(np.linspace(vmin, vmax, 5))
    cb.ax.set_yticklabels(['%.2f' % v for v in np.linspace(vmin, vmax, 5)])
    if kind == 'stress' and 'mask' in d.files:
        title += '（已排除固定端奇异区）'
    plt.title('%s  max=%.2f' % (title, vmax), fontsize=13, pad=10)
    fig.savefig(out_png, dpi=125, bbox_inches='tight', facecolor='white')
    plt.close(fig)
    return vmax


def compress_embed(html, img_names, base_dir, quality=85):
    """把 html 中 src="name.png" 替换为压缩后的 jpeg base64。"""
    s = html
    for name in dict.fromkeys(img_names):
        path = os.path.join(base_dir, name)
        if not os.path.exists(path):
            continue
        im = Image.open(path).convert('RGB')
        buf = io.BytesIO()
        im.save(buf, 'JPEG', quality=quality, optimize=True)
        b64 = base64.b64encode(buf.getvalue()).decode('ascii')
        s = s.replace('src="%s"' % name, 'src="data:image/jpeg;base64,%s"' % b64)
    return s


PRINT_CSS = '''
@page{size:A4;margin:12mm}
@media print{
 body{padding:0;max-width:none;color:#111;-webkit-print-color-adjust:exact;print-color-adjust:exact}
 h1,h2,h3{page-break-after:avoid;break-after:avoid}
 table,.imgwrap,.note,.warn,.ok,.meta,figure{page-break-inside:avoid;break-inside:avoid}
 .grid2{page-break-inside:avoid;break-inside:avoid}
 img{max-width:100%;page-break-inside:avoid;break-inside:avoid}
 tr{page-break-inside:avoid}
}
'''

HTML_HEAD = '''<!DOCTYPE html><html lang="zh-CN"><head><meta charset="UTF-8">
<title>%(title)s</title><style>
body{font-family:"Microsoft YaHei","SimHei",sans-serif;line-height:1.7;max-width:1080px;margin:0 auto;padding:32px;color:#222;background:#fff}
h1{text-align:center;color:#1F3864;border-bottom:3px solid #1F3864;padding-bottom:12px}
h2{color:#1F3864;border-left:5px solid #2E75B6;padding-left:12px;margin-top:36px}
h3{color:#2E75B6}
table{border-collapse:collapse;width:100%%;margin:16px 0;font-size:14px}
th,td{border:1px solid #9DC3E6;padding:8px 10px;text-align:center}
th{background:#D9E2F3;color:#1F3864}
tr:nth-child(even){background:#F2F6FC}
.imgwrap{text-align:center;margin:18px 0}
img{max-width:880px;border:1px solid #ccc;box-shadow:0 2px 8px rgba(0,0,0,.08)}
.ok{background:#E2EFDA;border-left:4px solid #548235;padding:12px 16px;margin:16px 0}
.warn{background:#FCE4D6;border-left:4px solid #C00000;padding:12px 16px;margin:16px 0}
.note{background:#FFF2CC;border-left:4px solid #BF8F00;padding:12px 16px;margin:16px 0}
.meta{color:#555;font-size:14px;text-align:center;margin-bottom:24px}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:12px}
.cap{font-size:13px;color:#555;margin-top:4px;text-align:center}
%(print_css)s
</style></head><body>
'''


# 工况内部 key -> 界面显示标签（与 app_qt.py 载荷方向勾选框一致）
_DIR_LABEL = {'P_X': '+X', 'C_axialX': '-X', 'P_Y': '+Y',
              'B_sideY': '-Y', 'P_Z': '+Z', 'A_downZ': '-Z'}


def _dname(name):
    """把工况内部 key 转成界面显示标签（+X/-X…）；未知名字原样返回。"""
    return _DIR_LABEL.get(name, name)


def build_report(cfg, results, meta, out_dir, title='应力分析报告'):
    """生成完整 HTML 报告（图片内嵌）。返回 html 路径与图片文件名列表。"""
    # CATIA 原生对标结果：若 out_dir 已有 catia_compare.json 则一并纳入报告。
    # 从文件读而非内存传参，保证"先对标、后出报告"或重开程序后仍能带上。
    cmp_rows = []
    cmp_path = os.path.join(out_dir, 'catia_compare.json')
    if os.path.exists(cmp_path):
        try:
            with open(cmp_path, encoding='utf-8') as f:
                cmp_rows = json.load(f)
            if not isinstance(cmp_rows, list):
                cmp_rows = []
        except Exception:
            cmp_rows = []

    imgs = []
    # 网格图（取第一个结果）
    first = results[0]['npz'] if results else None
    if first:
        plot_mesh(first, os.path.join(out_dir, 'mesh.png'))
        imgs.append('mesh.png')

    # 每个工况：应力云图 + 位移云图
    for r in results:
        plot_contour(r['npz'], os.path.join(out_dir, 'vm_%s.png' % r['tag']), 'stress')
        plot_contour(r['npz'], os.path.join(out_dir, 'disp_%s.png' % r['tag']), 'disp')
        imgs.append('vm_%s.png' % r['tag'])
        imgs.append('disp_%s.png' % r['tag'])

    allow_s = cfg['allow_stress']; allow_d = cfg['allow_disp']
    err_limit = meta.get('error_limit', cfg.get('error_limit', 20.0))
    head = HTML_HEAD % dict(title=title, print_css=PRINT_CSS)
    parts = [head]
    parts.append('<h1>%s</h1>' % title)
    parts.append('<div class="meta">生成时间：%s ｜ 求解器：通用线弹性静力 C3D4</div>' %
                 __import__('datetime').datetime.now().strftime('%Y-%m-%d %H:%M'))

    # 参数表
    parts.append('<h2>1. 分析参数</h2><table>')
    parts.append('<tr><th>项目</th><th>数值</th><th>项目</th><th>数值</th></tr>')
    parts.append('<tr><td>STEP</td><td>%s</td><td>网格</td><td>%g mm / %d 单元</td></tr>' %
                 (os.path.basename(cfg['step_path']), cfg['mesh_size'], meta['nelems']))
    parts.append('<tr><td>弹性模量 E</td><td>%g MPa</td><td>泊松比 ν</td><td>%g</td></tr>' %
                 (cfg['E'], cfg['NU']))
    parts.append('<tr><td>密度 ρ</td><td>%g kg/m³</td><td>焊接件自重</td><td>%g kg</td></tr>' %
                 (cfg['rho']*1e9, cfg['mass_arm']))
    parts.append('<tr><td>外加载荷</td><td>%g kg</td><td>许用应力</td><td>%g MPa</td></tr>' %
                 (cfg['mass_load'], allow_s))
    parts.append('<tr><td>位移限值</td><td>%g mm</td><td>节点数</td><td>%d</td></tr>' %
                 (allow_d, meta['nnodes']))
    parts.append('<tr><td>固定面 tag</td><td>%s</td><td>加载面 tag</td><td>%s</td></tr>' %
                 (','.join(map(str, meta.get('fixed_tags', []))),
                  ','.join(map(str, meta.get('load_tags', [])))))
    parts.append('<tr><td>奇异区排除</td><td>距固定面 &gt; %g mm</td><td>排除单元</td><td>%d / %d</td></tr>' %
                 (meta.get('standoff', cfg.get('standoff', 15.0)),
                  meta.get('excluded_elems', 0), meta['nelems']))
    parts.append('<tr><td>网格误差上限</td><td>%g %%</td><td>本次最大误差率</td><td>%.2f %%</td></tr>' %
                 (meta.get('error_limit', cfg.get('error_limit', 20.0)),
                  meta.get('max_error', 0.0)))
    wz = meta.get('weld_zones', [])
    wl = meta.get('weld_lines', [])
    n_weld = len(wz) + len(wl)
    wz_txt = ('%d 处（点 %d / 线 %d），见下文' % (n_weld, len(wz), len(wl))) if n_weld else '无'
    parts.append('<tr><td>焊缝豁免区</td><td>%s</td><td>豁免单元</td><td>%d</td></tr>' %
                 (wz_txt, meta.get('weld_excluded', 0)))
    parts.append('</table>')
    parts.append('<div class="note">固定端为理想刚性约束，局部存在网格相关的应力奇异。'
                 '本报告以距固定面 %g mm 以外的<b>工程应力</b>作为强度判据；'
                 '应力云图中奇异区以灰色显示，不参与色标最大值和合格判定。</div>' %
                 meta.get('standoff', cfg.get('standoff', 15.0)))

    # 网格图 + 网格误差估计
    parts.append('<h2>2. CAE 网格与网格误差</h2>')
    parts.append('<div class="imgwrap"><img src="mesh.png"></div>')
    max_err = meta.get('max_error', 0.0)
    grid_ok = meta.get('grid_ok', True)
    parts.append('<div class="note"><b>网格误差率（Global Error Rate）</b>对标 CATIA GPS 同名传感器，'
                 '采用基于应变能的 ZZ 误差估计：比较单元常应力与节点光滑应力场的能量范数偏差，'
                 '已排除固定端奇异区。该值与网格尺寸直接挂钩——网格越细，误差率越低。'
                 '本次采用 %g mm 网格，最大误差率 <b>%.2f%%</b>（上限 %g%%）。</div>'
                 % (meta.get('mesh_size', cfg['mesh_size']), max_err, err_limit))
    if not grid_ok:
        parts.append('<div class="warn"><b>提示：网格误差率超过上限。</b>'
                     '当前 %.2f%% &gt; %g%%，说明网格偏粗、离散误差较大，'
                     '应力/位移数值精度受影响。建议将网格尺寸减小（约按 0.7 倍递减）后重新分析，'
                     '直到误差率降至上限以内、且应力/位移结果趋于稳定。</div>'
                     % (max_err, err_limit))
    else:
        parts.append('<div class="ok"><b>网格误差率 %.2f%% 在 %g%% 上限以内，网格精度满足要求。</b></div>'
                     % (max_err, err_limit))

    # 焊缝豁免区说明
    wz = meta.get('weld_zones', [])
    wl = meta.get('weld_lines', [])
    if wz or wl:
        wz_rows = ''.join('<li>豁免球：球心 (%.1f, %.1f, %.1f) mm，半径 %.1f mm</li>' %
                          (z[0], z[1], z[2], z[3]) for z in wz)
        wl_rows = ''.join('<li>豁免线：(%.1f, %.1f, %.1f) → (%.1f, %.1f, %.1f) mm，半径 %.1f mm</li>' %
                          tuple(x[:7]) for x in wl)
        parts.append('<div class="note"><b>焊缝应力奇点豁免</b>：焊接件在焊缝/焊趾处存在几何尖角，'
                     '有限元网格在此产生局部应力奇异（数值假象）；实际制造中焊缝已补焊填平，'
                     '该处高应力并不代表真实失效风险。本次对以下 %d 处焊缝区单元不计入工程应力判定'
                     '（云图中以灰色显示）：<ul>%s%s</ul>共剔除 %d 个单元。'
                     '固定端奇异区（&gt;%g mm）同样已排除。</div>'
                     % (len(wz) + len(wl), wz_rows, wl_rows,
                        meta.get('weld_excluded', 0),
                        meta.get('standoff', cfg.get('standoff', 15.0))))

    # 结果表
    parts.append('<h2>3. 计算结果与校核</h2>')
    parts.append('<table><tr><th>工况</th><th>g</th><th>峰值应力 MPa</th><th>工程应力 MPa</th>'
                 '<th>最大位移 mm</th><th>安全系数</th><th>网格误差率</th>'
                 '<th>应力判定</th><th>位移判定</th></tr>')
    for r in results:
        er = r.get('error_rate')
        er_txt = ('%.2f%% %s' % (er, '✔' if er <= err_limit else '✘')) if er is not None else '—'
        parts.append('<tr><td>%s</td><td>%g</td><td>%.2f</td><td>%.2f</td><td>%.4f</td><td>%.2f</td>'
                     '<td>%s</td><td>%s</td><td>%s</td></tr>' %
                     (_dname(r['name']), r['g'], r['peak'], r['eng'], r['umax'], r['sf_eng'],
                      er_txt,
                      ('合格' if r['ok_stress'] else '超限'),
                      ('合格' if r['ok_disp'] else '超限')))
    parts.append('</table>')

    all_ok = all(r['ok_stress'] and r['ok_disp'] for r in results)
    grid_ok = meta.get('grid_ok', True)
    grid_note = ('；网格误差率 %.2f%% ≤ %g%%，网格精度合格' % (max_err, err_limit)) if grid_ok \
                else ('；但网格误差率 %.2f%% 超 %g%%，需细化网格后复核' % (max_err, err_limit))
    if all_ok:
        cls = 'ok' if grid_ok else 'warn'
        parts.append('<div class="%s"><b>结论：全部工况满足许用应力 ≤ %g MPa、位移 ≤ %g mm 判据，合格%s。</b></div>'
                     % (cls, allow_s, allow_d, grid_note))
    else:
        bad = [('%s %gg' % (_dname(r['name']), r['g'])) for r in results
               if not (r['ok_stress'] and r['ok_disp'])]
        parts.append('<div class="warn"><b>结论：以下工况超限：%s。需加强或减载%s。</b></div>'
                     % ('、'.join(bad), grid_note))

    # ===== CATIA 原生对标（若 results 目录已有对标数据） =====
    if cmp_rows:
        parts.append('<h2>4. CATIA 原生静力对标</h2>')
        parts.append('<div class="note">下列结果由 CATIA V5 GPS 原生静力求解器，'
                     '按与本工具【完全相同的质量与载荷口径】对同一模型计算得出，'
                     '用于交叉验证本工具的应力与位移结果。'
                     '应力/位移比 = CATIA ÷ 本工具，比值越接近 1 表明两者越一致。</div>')
        parts.append('<table><tr><th>工况</th><th>g</th><th>CATIA应力 MPa</th>'
                     '<th>本工具应力 MPa</th><th>应力比</th>'
                     '<th>CATIA位移 mm</th><th>本工具位移 mm</th><th>位移比</th>'
                     '<th>CATIA误差率</th></tr>')
        def _fv(v, p=3):
            return ('%.*f' % (p, v)) if isinstance(v, (int, float)) else '—'
        for c in cmp_rows:
            er = c.get('err')
            parts.append('<tr><td>%s</td><td>%g</td><td>%s</td><td>%s</td><td>%s</td>'
                         '<td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>' % (
                             _dname(c.get('name', '—')), c.get('g', 0),
                             _fv(c.get('mises'), 3), _fv(c.get('self_vm'), 3),
                             _fv(c.get('vm_ratio'), 3),
                             _fv(c.get('disp'), 4), _fv(c.get('self_u'), 4),
                             _fv(c.get('u_ratio'), 3),
                             _fv(er, 2) if er is not None else '—'))
        parts.append('</table>')
        vr = [c['vm_ratio'] for c in cmp_rows if isinstance(c.get('vm_ratio'), (int, float))]
        ur = [c['u_ratio'] for c in cmp_rows if isinstance(c.get('u_ratio'), (int, float))]
        sm = []
        if vr:
            sm.append('应力比中位 <b>%.3f</b>（范围 %.3f ~ %.3f）'
                      % (np.median(vr), min(vr), max(vr)))
        if ur:
            sm.append('位移比中位 <b>%.3f</b>（范围 %.3f ~ %.3f）'
                      % (np.median(ur), min(ur), max(ur)))
        if sm:
            parts.append('<div class="ok"><b>对标汇总（%d 个工况）：</b>%s。</div>'
                         % (len(cmp_rows), '，'.join(sm)))

    # 云图
    parts.append('<h2>5. 应力云图（von Mises）</h2>')
    for r in results:
        parts.append('<div class="imgwrap"><img src="vm_%s.png"><div class="cap">%s %gg — 工程应力 %.2f MPa（峰值 %.2f MPa，仅参考）</div></div>'
                     % (r['tag'], _dname(r['name']), r['g'], r['eng'], r['peak']))
    parts.append('<h2>6. 变形云图（放大 30 倍）</h2>')
    for r in results:
        parts.append('<div class="imgwrap"><img src="disp_%s.png"><div class="cap">%s %gg — 最大位移 %.4f mm</div></div>'
                     % (r['tag'], _dname(r['name']), r['g'], r['umax']))

    # ===== 6. 改正措施与建议（按结果动态生成） =====
    parts.append('<h2>7. 改正措施与建议</h2>')
    advice = []

    # 找最危险工况（按工程应力安全系数）
    worst = min(results, key=lambda r: r['sf_eng']) if results else None
    stress_bad = [r for r in results if not r.get('ok_stress', True)]
    disp_bad = [r for r in results if not r.get('ok_disp', True)]

    if stress_bad:
        wr = min(stress_bad, key=lambda r: r['sf_eng'])
        over = wr['eng']/allow_s - 1
        advice.append(
            '<b>应力超限（%s %gg，工程应力 %.2f MPa，超 %.1f%%）：</b>'
            '优先在%s方向的高应力区加强结构——增加焊缝有效截面、加大侧板/筋板厚度、'
            '增设加强筋或过渡圆角以降低应力集中；在满足刚度前提下可减轻远离高应力区的冗余质量。'
            % (_dname(wr['name']), wr['g'], wr['eng'], over*100, _dname(wr['name'])))
    elif worst and worst['sf_eng'] < 1.3:
        advice.append(
            '<b>应力裕度偏低（最危险工况 %s，安全系数仅 %.2f）：</b>'
            '虽未超限，但裕度不足。建议对高应力区做局部加强或加大圆角过渡，'
            '把安全系数提升到 1.3 以上，以覆盖载荷波动与模型简化误差。'
            % (_dname(worst['name']), worst['sf_eng']))
    else:
        advice.append('<b>强度：</b>各工况工程应力均在许用 %g MPa 以内，安全系数 %.2f 以上，'
                      '强度储备满足要求，无需加强。' %
                      (allow_s, min(r['sf_eng'] for r in results)))

    if disp_bad:
        wr = max(disp_bad, key=lambda r: r['umax'])
        advice.append(
            '<b>位移超限（%s %gg，最大位移 %.4f mm &gt; %g mm）：</b>'
            '需提高结构刚度：加厚受力板件、增大截面惯性矩、缩短悬臂长度或增加支撑/筋板；'
            '同时复核该工况载荷是否可优化（减载、改变抓取姿态或增加辅助支撑）。'
            % (_dname(wr['name']), wr['g'], wr['umax'], allow_d))
    elif worst:
        umax_all = max(r['umax'] for r in results)
        advice.append('<b>刚度：</b>最大位移 %.4f mm ≤ %g mm，定位精度满足要求。'
                      '若实物装配后定位仍偏差，需检查间隙、配合与装配误差（不在本有限元模型内）。'
                      % (umax_all, allow_d))

    if not grid_ok:
        advice.append(
            '<b>网格精度：</b>误差率 %.2f%% 超过上限 %g%%，结果数值精度不足。'
            '把网格尺寸按 0.7 倍递减（如 %g→%.1f mm）重算，'
            '直到误差率达标且应力/位移变化 &lt;5%%，再以细化后的结果作为判定依据。'
            % (max_err, err_limit, meta.get('mesh_size', cfg.get('mesh_size', 9.0)),
               meta.get('mesh_size', cfg.get('mesh_size', 9.0))*0.7))
    else:
        advice.append('<b>网格精度：</b>误差率 %.2f%% 在上限内，网格划分合理。' % max_err)

    weld_points = meta.get('weld_zones', [])
    weld_lines = meta.get('weld_lines', [])
    if weld_points or weld_lines:
        advice.append(
            '<b>焊缝奇点：</b>焊缝/焊趾处为几何尖角，有限元应力奇异，实际已补焊填平，'
            '属数值假象。本次已对 %d 处焊缝区（点 %d / 线 %d）做豁免、剔除 %d 个奇异单元，'
            '不参与判定。建议制造时保证焊缝饱满、焊脚尺寸连续；如需评估焊缝本身强度，'
            '应另做焊缝专项分析（本线弹性模型不含焊缝强度与热影响区）。'
            % (len(weld_points) + len(weld_lines), len(weld_points), len(weld_lines),
               meta.get('weld_excluded', 0)))
    else:
        advice.append('<b>焊缝提示：</b>若实物焊缝处出现局部高应力报警，多为几何尖角引起的数值奇点'
                      '（实际已补焊填平），可在工具中选"单击设焊缝豁免线/点"，像 CATIA 一样点中边线'
                      '即可豁免整条焊缝；焊缝本身强度需另行专项校核，不在本线弹性分析范围。')

    advice.append('<b>后续验证：</b>本分析为线弹性静力、按刚接合并多实体、2g 惯性载荷的简化校核，'
                  '结论用于方案判断与迭代；正式签发前建议用 CATIA GPS / Abaqus / ANSYS '
                  '做二阶单元复核，并结合实物静载/振动试验确认。')

    parts.append('<ol>' + ''.join('<li>%s</li>' % a for a in advice) + '</ol>')

    parts.append('</body></html>')
    html = ''.join(parts)
    html = compress_embed(html, imgs, out_dir)
    path = os.path.join(out_dir, 'report.html')
    with open(path, 'w', encoding='utf-8') as f:
        f.write(html)
    return path, imgs


# ==================== CATIA 原生分析报告 ====================
def _load_catia_field(path, ncol):
    """读 CATIA 导出的节点场 txt（前3行是表头，末尾可能多余制表符）。"""
    rows = []
    with open(path, encoding='utf-8', errors='ignore') as f:
        for i, line in enumerate(f):
            if i < 3:
                continue
            p = [x for x in line.rstrip('\n\r').split('\t') if x.strip() != '']
            if len(p) < ncol:
                continue
            try:
                rows.append([float(x) for x in p[:ncol]])
            except ValueError:
                pass
    return np.array(rows)


def plot_catia_contour(vm_txt, disp_txt, npz_path, out_png, kind='stress',
                       scale=30.0, vmax_override=None, cmap='jet'):
    """把 CATIA 节点场插值到自研网格外壳，画应力/变形云图（与自研同款立体图）。

    CATIA txt 只有节点坐标+数值，没有网格面片；用 cKDTree 把 CATIA 节点值
    映射到该工况自研 npz 的网格节点上，再用自研 tetra 的外表面填色。
    数值是 CATIA 的，形状/画法与自研报告一致。
    """
    d = np.load(npz_path)
    pts, tetra = d['points'], d['tetra']
    faces, _ = _outer_faces(tetra)

    if kind == 'stress':
        f = _load_catia_field(vm_txt, 4)          # x,y,z,vm
        tree = cKDTree(f[:, :3])
        _, idx = tree.query(pts, k=1)
        nval = f[idx, 3]                          # 映射节点应力
        fvals = np.array([nval[fa].mean() for fa in faces])
        u = None
        title = 'CATIA von Mises 应力云图'
        label = '应力 (MPa)'
    else:
        f = _load_catia_field(disp_txt, 6)        # x,y,z,c1,c2,c3
        tree = cKDTree(f[:, :3])
        _, idx = tree.query(pts, k=1)
        U = f[idx, 3:6]                           # 映射节点位移
        nval = np.linalg.norm(U, axis=1)
        fvals = np.array([nval[fa].mean() for fa in faces])
        u = U
        title = 'CATIA 变形云图（放大 %g 倍）' % scale
        label = '合位移 (mm)'

    vmin = float(np.nanmin(fvals))
    vmax = float(vmax_override) if vmax_override else float(np.nanmax(fvals))
    if vmax - vmin < 1e-12:
        vmax = vmin + 1e-6
    cmap_obj = plt.get_cmap(cmap).copy()
    cmap_obj.set_bad('#D9D9D9')
    norm = plt.Normalize(vmin=vmin, vmax=vmax)
    ppts = pts if u is None else pts + u * scale

    fig = plt.figure(figsize=(7.5, 6))
    ax = fig.add_subplot(111, projection='3d')
    poly = [[ppts[i] for i in fa] for fa in faces]
    cols = cmap_obj(norm(fvals))
    pc = Poly3DCollection(poly, facecolors=cols, edgecolors='none', alpha=0.95)
    ax.add_collection3d(pc)
    _setup_3d(ax, ppts)
    sm = plt.cm.ScalarMappable(cmap=cmap_obj, norm=norm)
    sm.set_array([])
    cb = fig.colorbar(sm, ax=ax, shrink=0.62, pad=0.04)
    cb.set_label(label, fontsize=11)
    cb.set_ticks(np.linspace(vmin, vmax, 5))
    cb.ax.set_yticklabels(['%.2f' % v for v in np.linspace(vmin, vmax, 5)])
    plt.title('%s  max=%.2f' % (title, vmax), fontsize=13, pad=10)
    fig.savefig(out_png, dpi=125, bbox_inches='tight', facecolor='white')
    plt.close(fig)
    return vmax


def plot_catia_maxloc(vm_txt, npz_path, out_png, vmax_override=None, cmap='jet'):
    """在 CATIA 应力云图上用引线+标注框指出最大应力点（仿 CATIA 原生 Global Maximum 标注）。

    最大应力值/坐标取 CATIA 节点场真值；位置按该工况显示网格投影到图上，
    箭头精确指向最大点，框内写明数值与坐标，方便设计者定位修改。
    返回 (max_val, (x,y,z))。
    """
    from scipy.spatial import cKDTree as _CKDTree
    from mpl_toolkits.mplot3d import proj3d

    d = np.load(npz_path)
    pts, tetra = d['points'], d['tetra']
    faces, _ = _outer_faces(tetra)

    f = _load_catia_field(vm_txt, 4)              # x,y,z,vm
    im = int(f[:, 3].argmax())
    mx, my, mz, mval = [float(v) for v in f[im]]  # CATIA 真值

    tree = _CKDTree(f[:, :3])
    _, idx = tree.query(pts, k=1)
    nval = f[idx, 3]
    fvals = np.array([nval[fa].mean() for fa in faces])
    vmin = float(np.nanmin(fvals))
    vmax = float(vmax_override) if vmax_override else mval
    if vmax - vmin < 1e-12:
        vmax = vmin + 1e-6

    cmap_obj = plt.get_cmap(cmap).copy()
    cmap_obj.set_bad('#D9D9D9')
    norm = plt.Normalize(vmin=vmin, vmax=vmax)

    W, H = 960, 760
    fig = plt.figure(figsize=(W / 100.0, H / 100.0), dpi=100)
    ax = fig.add_subplot(111, projection='3d')
    poly = [[pts[i] for i in fa] for fa in faces]
    pc = Poly3DCollection(poly, facecolors=cmap_obj(norm(fvals)),
                          edgecolors='none', alpha=0.95)
    ax.add_collection3d(pc)
    _setup_3d(ax, pts)
    ax.view_init(elev=28, azim=140)   # 立体视角，露出顶部凸台根部
    # 最大点邻域高亮球：把峰值附近的一点网格节点画成红色半透明球，
    # 即使高应力在内表面被外壳遮挡，也能直观看到“就是这个位置”。
    hi = np.where(nval >= 0.85 * mval)[0]
    if hi.size == 0:
        hi = np.array([int(np.argmax(nval))])
    ax.scatter(pts[hi, 0], pts[hi, 1], pts[hi, 2],
               c='#FF2B2B', s=26, depthshade=False, alpha=0.95, zorder=5)
    sm = plt.cm.ScalarMappable(cmap=cmap_obj, norm=norm); sm.set_array([])
    cb = fig.colorbar(sm, ax=ax, shrink=0.68, pad=0.02)
    cb.set_label('von Mises 应力 (MPa)', fontsize=11)
    fig.subplots_adjust(left=0.0, right=0.86, top=1.0, bottom=0.0)
    fig.canvas.draw()

    # 最大点在显示网格上的位置 -> 投影到像素
    ptree = _CKDTree(pts)
    _, mi = ptree.query(np.array([mx, my, mz]), k=1)
    px, py, pz = pts[int(mi)]
    x2, y2, _ = proj3d.proj_transform(px, py, pz, ax.get_proj())
    disp = ax.transData.transform((x2, y2))
    cx, cy = float(disp[0]), H - float(disp[1])   # PIL 左上原点
    fig.savefig(out_png, dpi=100, facecolor='white')
    plt.close(fig)

    # PIL 叠加：红色十字 + 引线 + 标注框（仿 CATIA Global Maximum）
    from PIL import ImageDraw, ImageFont
    img = Image.open(out_png).convert('RGB')
    dr = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype('C:/Windows/Fonts/msyhbd.ttc', 17)
        font_s = ImageFont.truetype('C:/Windows/Fonts/msyh.ttc', 14)
    except Exception:
        font = ImageFont.load_default(); font_s = font

    # 最大点标记：红色双圈 + 十字
    r = 9
    dr.ellipse([cx-r, cy-r, cx+r, cy+r], outline=(230, 30, 30), width=3)
    dr.ellipse([cx-4, cy-4, cx+4, cy+4], fill=(255, 60, 60))
    dr.line([cx-14, cy, cx+14, cy], fill=(230, 30, 30), width=2)
    dr.line([cx, cy-14, cx, cy+14], fill=(230, 30, 30), width=2)

    txt = 'Global Maximum: %.2f MPa' % mval
    txt2 = '位置 (X,Y,Z) = (%.0f, %.0f, %.0f)' % (mx, my, mz)
    bb = dr.textbbox((0, 0), txt, font=font)
    tw = max(bb[2] - bb[0], dr.textbbox((0, 0), txt2, font=font_s)[2]) + 24
    th = 58
    # 标注框放最大点上方；靠边时内移
    bx = max(12, min(cx - tw / 2, W - tw - 12))
    by = cy - 96
    if by < 12:
        by = cy + 30
    by = min(by, H - th - 12)
    # 引线：从框底部中央到最大点
    dr.line([bx + tw / 2, by + th, cx, cy], fill=(230, 120, 20), width=3)
    dr.polygon([(cx, cy), (cx-6, cy-11), (cx+6, cy-11)], fill=(230, 120, 20))
    # 橙色框 + 文字
    dr.rectangle([bx, by, bx+tw, by+th], fill=(255, 170, 40), outline=(180, 90, 0), width=2)
    dr.text((bx+12, by+8), txt, font=font, fill=(40, 20, 0))
    dr.text((bx+12, by+32), txt2, font=font_s, fill=(70, 40, 0))
    img.save(out_png)
    return mval, (mx, my, mz)


def hstack_pair(img_paths, labels, out_path):
    """把多张 PNG 横向拼成一张，每张上方带工况标签（用于相反方向并排对比）。"""
    from PIL import Image, ImageDraw, ImageFont
    ims = [Image.open(p).convert('RGB') for p in img_paths]
    gap = 14
    label_h = 46
    width = sum(im.width for im in ims) + gap * (len(ims) - 1)
    height = max(im.height for im in ims) + label_h
    canvas = Image.new('RGB', (width, height), 'white')
    dr = ImageDraw.Draw(canvas)
    try:
        font = ImageFont.truetype('C:/Windows/Fonts/msyhbd.ttc', 20)
    except Exception:
        font = ImageFont.load_default()
    x = 0
    for im, lab in zip(ims, labels):
        dr.rectangle([x, 0, x + im.width, label_h - 2], fill=(226, 234, 246))
        dr.text((x + 12, 9), lab, font=font, fill=(18, 40, 72))
        canvas.paste(im, (x, label_h))
        x += im.width + gap
    canvas.save(out_path)
    return os.path.basename(out_path)


def build_catia_report(cfg, out_dir, title='CATIA 原生静力分析报告'):
    """生成 CATIA 原生分析独立报告 catia_report.html（图片内嵌）。

    数据来源：out_dir/catia_compare.json（峰值/误差/对标）+
    各工况节点场 catia_vm_<tag>.txt / catia_disp_<tag>.txt（画云图）。
    节点场由对标流程逐工况保存；缺失时该工况只列数值、云图位留说明。
    """
    from scipy.spatial import cKDTree as _CKDTree
    global cKDTree
    cKDTree = _CKDTree

    cmp_path = os.path.join(out_dir, 'catia_compare.json')
    if not os.path.exists(cmp_path):
        raise FileNotFoundError('找不到 %s，请先跑 CATIA 对标' % cmp_path)
    with open(cmp_path, encoding='utf-8') as f:
        rows = json.load(f)
    if not isinstance(rows, list) or not rows:
        raise ValueError('catia_compare.json 为空')

    allow_s = cfg.get('allow_stress', 50.0)
    allow_d = cfg.get('allow_disp', 0.2)
    meta = cfg.get('meta', {}) if isinstance(cfg.get('meta'), dict) else {}
    imgs = []

    # 逐工况画图（有节点场才画）
    def tag_of(r):
        return r.get('tag') or ('%s_g%s' % (r['name'], int(r['g']) if float(r['g']).is_integer() else r['g']))

    cloud = {}
    maxloc = {}
    for r in rows:
        tag = tag_of(r)
        vm_txt = os.path.join(out_dir, 'catia_vm_%s.txt' % tag)
        disp_txt = os.path.join(out_dir, 'catia_disp_%s.txt' % tag)
        npz = os.path.join(out_dir, 'res_%s.npz' % tag)
        if not (os.path.exists(vm_txt) and os.path.exists(disp_txt) and os.path.exists(npz)):
            cloud[tag] = None
            continue
        try:
            vm_png = 'catia_vm_%s.png' % tag
            disp_png = 'catia_disp_%s.png' % tag
            maxloc_png = 'catia_maxloc_%s.png' % tag
            plot_catia_contour(vm_txt, disp_txt, npz, os.path.join(out_dir, vm_png),
                               'stress', vmax_override=r.get('mises'))
            plot_catia_contour(vm_txt, disp_txt, npz, os.path.join(out_dir, disp_png),
                               'disp', scale=30.0, vmax_override=r.get('disp'))
            mval, mcoord = plot_catia_maxloc(vm_txt, npz, os.path.join(out_dir, maxloc_png),
                                             vmax_override=r.get('mises'))
            cloud[tag] = (vm_png, disp_png, maxloc_png)
            maxloc[tag] = (mval, mcoord)
            imgs.append(maxloc_png)   # 超限工况的定位图会被嵌入报告
        except Exception:
            cloud[tag] = None

    # 相反方向配对（与界面一致）：±X=P_X/C_axialX, ±Y=P_Y/B_sideY, ±Z=P_Z/A_downZ
    AXIS_PAIRS = [('±X', 'P_X', 'C_axialX'), ('±Y', 'P_Y', 'B_sideY'), ('±Z', 'P_Z', 'A_downZ')]

    def make_pairs(kind_idx, prefix):
        """按方向对生成并排对比图，返回 [(axis_title, paired_png, [行...]), ...]。"""
        out = []
        for axis, npos, nneg in AXIS_PAIRS:
            members = [r for r in rows if r.get('name') in (npos, nneg)]
            # 只保留有云图的工况，按 npos,nneg 顺序排
            members = [r for n in (npos, nneg) for r in members if r.get('name') == n
                       and cloud.get(tag_of(r))]
            if not members:
                continue
            paths = [os.path.join(out_dir, cloud[tag_of(r)][kind_idx]) for r in members]
            labels = ['%s %gg' % (_dname(r['name']), r['g']) for r in members]
            png = hstack_pair(paths, labels, os.path.join(out_dir, prefix + axis.replace('±', '') + '.png'))
            imgs.append(png)
            out.append((axis, png, members))
        return out

    stress_pairs = make_pairs(0, 'pair_stress_')
    disp_pairs = make_pairs(1, 'pair_disp_')

    head = HTML_HEAD % dict(title=title, print_css=PRINT_CSS)
    parts = [head, '<h1>%s</h1>' % title]
    parts.append('<div class="meta">生成时间：%s ｜ 求解器：CATIA V5 GPS 原生静力（线弹性）</div>'
                 % __import__('datetime').datetime.now().strftime('%Y-%m-%d %H:%M'))
    parts.append('<div class="note">本报告由 <b>CATIA V5 GPS 原生静力求解器</b>计算，'
                 '质量与载荷口径与本工具自研分析一致。应力/位移云图为 CATIA 计算的节点结果，'
                 '按节点坐标映射到显示网格渲染；标注峰值为 CATIA 节点精确值。'
                 '用于与自研结果交叉验证，正式签发建议二阶单元复核。</div>')

    # 1. 分析参数
    parts.append('<h2>1. 分析参数</h2><table>')
    parts.append('<tr><th>项目</th><th>数值</th><th>项目</th><th>数值</th></tr>')
    parts.append('<tr><td>STEP / 零件</td><td>%s</td><td>弹性模量 E</td><td>%s MPa</td></tr>' %
                 (os.path.basename(cfg.get('step_path', '—')), cfg.get('E', '—')))
    parts.append('<tr><td>泊松比 ν</td><td>%s</td><td>密度 ρ</td><td>%s kg/m³</td></tr>' %
                 (cfg.get('NU', '—'), ('%g' % (cfg['rho'] * 1e9)) if cfg.get('rho') else '—'))
    parts.append('<tr><td>焊接件自重</td><td>%s kg</td><td>外加载荷</td><td>%s kg</td></tr>' %
                 (cfg.get('mass_arm', '—'), cfg.get('mass_load', '—')))
    parts.append('<tr><td>许用应力</td><td>%g MPa</td><td>位移限值</td><td>%g mm</td></tr>' %
                 (allow_s, allow_d))
    parts.append('<tr><td>载荷方向</td><td>%s</td><td>g 档</td><td>%s</td></tr>' %
                 (', '.join(_dname(r['name']) for r in rows),
                  ', '.join(str(int(g)) if float(g).is_integer() else str(g)
                            for g in sorted(set(r['g'] for r in rows)))))
    parts.append('</table>')

    # 2. 结果与校核
    parts.append('<h2>2. CATIA 计算结果与校核</h2>')
    parts.append('<table><tr><th>工况</th><th>g</th><th>峰值应力 MPa</th><th>最大位移 mm</th>'
                 '<th>Error Rate %%</th><th>应力判定</th><th>位移判定</th></tr>')
    def _fv(v, p=3):
        return ('%.*f' % (p, v)) if isinstance(v, (int, float)) else '—'
    all_ok = True
    for r in rows:
        m, um = r.get('mises'), r.get('disp')
        ok_s = isinstance(m, (int, float)) and m <= allow_s
        ok_d = isinstance(um, (int, float)) and um <= allow_d
        all_ok = all_ok and ok_s and ok_d
        parts.append('<tr><td>%s</td><td>%g</td><td>%s</td><td>%s</td><td>%s</td>'
                     '<td>%s</td><td>%s</td></tr>' % (
                         _dname(r.get('name', '—')), r.get('g', 0), _fv(m, 3), _fv(um, 4),
                         _fv(r.get('err'), 2),
                         ('合格' if ok_s else '超限'), ('合格' if ok_d else '超限')))
    parts.append('</table>')
    if all_ok:
        parts.append('<div class="ok"><b>结论：全部工况 CATIA 应力 ≤ %g MPa、位移 ≤ %g mm，合格。</b></div>'
                     % (allow_s, allow_d))
    else:
        parts.append('<div class="warn"><b>结论：存在工况超限，需加强或减载。</b></div>')

    # 3. 与自研对标
    if any(r.get('vm_ratio') is not None for r in rows):
        parts.append('<h2>3. 与自研结果对标</h2>')
        parts.append('<div class="note">应力/位移比 = CATIA ÷ 自研，越接近 1 越一致。'
                     '差异主要来自：自研含固定端奇异的单元常应力、网格不同、材料参数略有差异。</div>')
        parts.append('<table><tr><th>工况</th><th>g</th><th>CATIA应力</th><th>自研应力</th>'
                     '<th>应力比</th><th>CATIA位移</th><th>自研位移</th><th>位移比</th></tr>')
        for r in rows:
            parts.append('<tr><td>%s</td><td>%g</td><td>%s</td><td>%s</td><td>%s</td>'
                         '<td>%s</td><td>%s</td><td>%s</td></tr>' % (
                             _dname(r.get('name', '—')), r.get('g', 0),
                             _fv(r.get('mises'), 3), _fv(r.get('self_vm'), 3), _fv(r.get('vm_ratio'), 3),
                             _fv(r.get('disp'), 4), _fv(r.get('self_u'), 4), _fv(r.get('u_ratio'), 3)))
        parts.append('</table>')

    # 4. 应力云图：相反方向并排对比（一张图看一对方向，减少页数）
    parts.append('<h2>4. von Mises 应力云图 · 相反方向对比（CATIA）</h2>')
    parts.append('<div class="note">每对相反方向（+/-）并排一张，便于直接对比；色标上限为该组峰值。</div>')
    if stress_pairs:
        for axis, png, members in stress_pairs:
            cap = ' ｜ '.join('%s %gg：峰值 %s MPa' % (_dname(r['name']), r['g'], _fv(r.get('mises'), 2))
                             for r in members)
            parts.append('<div class="imgwrap"><img src="%s"><div class="cap">%s — %s</div></div>'
                         % (png, axis, cap))
    else:
        parts.append('<div class="note">当前无逐工况节点场；请重跑 CATIA 对标以保存各工况云图数据。</div>')

    # 5. 变形云图：相反方向并排对比
    parts.append('<h2>5. 变形云图 · 相反方向对比（放大 30 倍，CATIA）</h2>')
    if disp_pairs:
        for axis, png, members in disp_pairs:
            cap = ' ｜ '.join('%s %gg：最大位移 %s mm' % (_dname(r['name']), r['g'], _fv(r.get('disp'), 4))
                             for r in members)
            parts.append('<div class="imgwrap"><img src="%s"><div class="cap">%s — %s</div></div>'
                         % (png, axis, cap))
    else:
        parts.append('<div class="note">当前无逐工况节点场；请重跑 CATIA 对标以保存各工况云图数据。</div>')

    # 6. 最大应力位置定位：只保留超限工况（超出许用应力的），局部标识放大说明
    parts.append('<h2>6. 最大应力位置定位（超限工况，设计修改参考）</h2>')
    parts.append('<div class="note">仅对<b>超出许用应力 %g MPa</b>的工况单独放大标注：'
                 '红色标记 + 引线指向最大应力节点，框内为 CATIA 节点真值与坐标，方便设计者直接定位修改。</div>'
                 % allow_s)
    over = [r for r in rows if isinstance(r.get('mises'), (int, float)) and r['mises'] > allow_s]
    nloc = 0
    for r in over:
        tag = tag_of(r)
        c = cloud.get(tag)
        if c and len(c) >= 3 and c[2]:
            nloc += 1
            mv, mc = maxloc.get(tag, (r.get('mises'), None))
            coord = ('(X,Y,Z)=(%.0f, %.0f, %.0f)' % mc) if mc else '坐标见图中标注'
            parts.append('<div class="imgwrap"><img src="%s"><div class="cap">'
                         '%s %gg ｜ 最大应力 %.2f MPa ｜ %s</div></div>'
                         % (c[2], _dname(r['name']), r['g'],
                            mv if isinstance(mv, (int, float)) else 0, coord))
    if not nloc:
        parts.append('<div class="note">当前无超限工况，或无逐工况节点场；若有超限工况请重跑 CATIA 对标以定位。</div>')

    # 7. 说明与建议
    parts.append('<h2>7. 说明与建议</h2><ol>')
    parts.append('<li>本报告云图为 CATIA GPS 原生计算的节点结果，按节点坐标映射到显示网格渲染，'
                 '形状与自研报告一致、数值为 CATIA 真值；标注峰值取 CATIA 节点精确值（非插值均值）。</li>')
    vr = [r['vm_ratio'] for r in rows if isinstance(r.get('vm_ratio'), (int, float))]
    if vr:
        parts.append('<li>应力比中位 <b>%.3f</b>（范围 %.3f ~ %.3f）；比值偏离 1 属正常，'
                     '主因是自研峰值含固定端奇异、网格与材料口径略有差异。</li>'
                     % (np.median(vr), min(vr), max(vr)))
    parts.append('<li>正式签发前建议用二阶单元进一步细化网格复核，并结合实物静载/振动试验确认。</li>')
    parts.append('</ol>')

    parts.append('</body></html>')
    html_str = ''.join(parts)
    html_str = compress_embed(html_str, imgs, out_dir)
    path = os.path.join(out_dir, 'catia_report.html')
    with open(path, 'w', encoding='utf-8') as f:
        f.write(html_str)
    return path, imgs
