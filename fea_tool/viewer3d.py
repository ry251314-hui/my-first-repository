# -*- coding: utf-8 -*-
"""轻量三维预览查看器。

自己做正交投影 + 屏幕空间拾取，避免 Matplotlib 3D pick_event 命中率低的问题。
操作习惯对齐 CATIA（中键为核心导航键）：
  中键按住 + 移动鼠标       = 上下左右平移
  中键按住 + 点一下右键松开 + 移动 = 缩放（上放大/下缩小）
  中键按住 + 右键按住不放 + 移动   = 旋转
  左键单击 = 选面/选线；滚轮 = 缩放（辅助）。
焊缝模式下可直接点选几何边线（线框高亮），按整条几何边生成胶囊形豁免带。
"""
import math
from collections import defaultdict
import numpy as np
import matplotlib.pyplot as plt
from matplotlib.figure import Figure
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
from matplotlib.collections import PolyCollection, LineCollection
from PySide6.QtCore import Qt


class ModelViewer(FigureCanvasQTAgg):
    """内嵌 Qt 的三维模型查看器。

    数据由 core.probe_step()['preview'] 提供：points/tris/tags/colors/edges/edge_tags。
    回调：
      on_pick(tag, x, y)                  左键单击命中面
      on_weld_pick(p3, x, y, edge_info)   焊缝模式：命中边线时 edge_info 非空，否则为点豁免
      on_hover(tag or None)               悬停面变化
      on_hover_edge(edge_tag or None, length) 悬停边线变化
    """

    def __init__(self, parent=None, figsize=(7.0, 5.2), dpi=100):
        self._fig = Figure(figsize=figsize, dpi=dpi)
        super().__init__(self._fig)
        self.ax = self._fig.add_axes([0.015, 0.015, 0.97, 0.97])
        self.ax.set_aspect('equal', adjustable='box')
        self.ax.axis('off')

        self.points = None
        self.tris = None
        self.tags = None
        self.base_colors = None
        self.edges = None
        self.edge_tags = None
        self.edge_groups = {}     # 几何边 tag -> [(node_i, node_j), ...]
        self.edge_lengths = {}    # 几何边 tag -> 总长 mm

        self.elev = 24.0
        self.azim = -58.0
        self.zoom = 1.0
        self.pan_dx = 0.0   # 视图平移（数据坐标），与缩放/旋转独立叠加
        self.pan_dy = 0.0
        self.center = np.zeros(3)

        self.sx = self.sy = self.depth = self.dep = None
        self.tri_depth = None
        self.draw_order = None
        self._limit = 1.0
        self.ex0 = self.ey0 = self.ex1 = self.ey1 = self.edge_depth = None

        self.shade = True            # 面方向光着色（CATIA 立体感）
        self.bg_mode = 'catia'       # 背景风格：catia / white / gray / dark
        self._bg_grad = None

        self.sel_color = {}          # tag -> (r,g,b) 选中/指派后的面颜色
        self.weld_zones = []         # [(x,y,z,r), ...] 点豁免球
        self.selected_weld_edges = set()  # 已选为焊缝豁免线的几何边 tag
        self.hover_tag = None
        self.hover_edge_tag = None
        self.hover_enabled = True

        self.on_pick = None
        self.on_weld_pick = None
        self.on_hover = None
        self.on_hover_edge = None
        self.weld_pick_active = False

        self._poly = None
        self._edge_artists = []
        self._weld_artists = []
        self._drag = None
        self._pressed = False
        self._btn_state = 0   # Qt 鼠标键位掩码，实时反映当前按住的键（含组合键）

        self.mpl_connect('button_press_event', self._on_press)
        self.mpl_connect('motion_notify_event', self._on_motion)
        self.mpl_connect('button_release_event', self._on_release)
        self.mpl_connect('scroll_event', self._on_scroll)

    # ---------- Qt 原生事件：跟踪真实多键状态，供 mpl 回调判断组合键 ----------
    def mousePressEvent(self, event):
        self._btn_state = self._flags_val(event.buttons())
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        self._btn_state = self._flags_val(event.buttons())
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self._btn_state = self._flags_val(event.buttons())
        super().mouseReleaseEvent(event)

    def leaveEvent(self, event):
        # 鼠标离开时清掉悬停高亮，避免残留
        if self.hover_tag is not None:
            self.set_hover(None)
        if self.hover_edge_tag is not None:
            self.set_hover_edge(None)
        super().leaveEvent(event)

    # ---------- 数据 ----------
    def set_model(self, preview):
        self.points = np.asarray(preview['points'], float)
        self.tris = np.asarray(preview['tris'], int)
        self.tags = np.asarray(preview['tags'], int)
        c = np.asarray(preview['colors'], float)
        if c.shape[1] == 3:
            c = np.column_stack([c, np.ones(len(c))])
        self.base_colors = c

        self.edges = np.asarray(preview.get('edges', []), dtype=int).reshape(-1, 2)
        raw_tags = np.asarray(preview.get('edge_tags', []), dtype=int)
        if len(raw_tags) != len(self.edges):
            raw_tags = np.zeros(len(self.edges), dtype=int)
        self.edge_tags = raw_tags
        self.edge_groups = defaultdict(list)
        for (i, j), tag in zip(self.edges, raw_tags):
            self.edge_groups[int(tag)].append((int(i), int(j)))
        self.edge_lengths = {}
        for tag, segs in self.edge_groups.items():
            self.edge_lengths[tag] = float(sum(
                np.linalg.norm(self.points[j] - self.points[i]) for i, j in segs))

        self.center = (self.points.min(axis=0) + self.points.max(axis=0)) / 2
        self.reset_view(redraw=False)
        self.redraw()

    def reset_view(self, redraw=True):
        self.elev, self.azim, self.zoom = 24.0, -58.0, 1.0
        self.pan_dx = 0.0
        self.pan_dy = 0.0
        if redraw:
            self.redraw()

    # ---------- 背景 ----------
    BG_MODE = {
        'catia': ('CATIA 渐变蓝', (0.13, 0.16, 0.30), (0.42, 0.46, 0.62)),
        'white': ('白色', (1.0, 1.0, 1.0), (1.0, 1.0, 1.0)),
        'gray':  ('浅灰', (0.82, 0.84, 0.88), (0.68, 0.70, 0.75)),
        'dark':  ('深色', (0.10, 0.11, 0.14), (0.18, 0.19, 0.24)),
    }

    def set_background(self, mode):
        """切换视图背景：catia(渐变蓝)/white/gray/dark。"""
        if mode not in self.BG_MODE:
            return
        self.bg_mode = mode
        self.redraw()

    def _draw_background(self):
        """在 axes 坐标里画背景渐变（用 transAxes，与缩放/平移无关）。"""
        if self._bg_grad is not None:
            try:
                self._bg_grad.remove()
            except Exception:
                pass
            self._bg_grad = None
        mode = getattr(self, 'bg_mode', 'catia')
        if mode not in self.BG_MODE:
            mode = 'catia'
        _, top, bottom = self.BG_MODE[mode]
        c_top = np.asarray(top, float)
        c_bot = np.asarray(bottom, float)
        grad = np.linspace(0, 1, 256)[:, None]
        # shape (256,1,3) 才会被 imshow 当作 RGB 图；(256,3) 会被当标量走 colormap(彩虹)。
        # origin=upper：第 0 行在顶部，令顶部=top、底部=bottom。
        colors = (c_top[None, None, :] * (1 - grad)[:, :, None]
                  + c_bot[None, None, :] * grad[:, :, None])
        self._bg_grad = self.ax.imshow(
            colors, origin='upper', aspect='auto', extent=[0, 1, 0, 1],
            transform=self.ax.transAxes, zorder=-1000, interpolation='bilinear')
        # figure 底色与背景中部一致，避免 axes 外圈露白边
        self._fig.patch.set_facecolor(tuple((c_top + c_bot) / 2))

    # ---------- 投影 ----------
    def _project(self):
        p = self.points - self.center
        e = math.radians(self.elev)
        a = math.radians(self.azim)
        d = np.array([math.cos(e)*math.cos(a), math.cos(e)*math.sin(a), math.sin(e)])
        r = np.array([-math.sin(a), math.cos(a), 0.0])
        u = np.cross(d, r)
        sx = p @ r
        sy = p @ u
        dep = p @ d
        span = max(np.ptp(sx), np.ptp(sy), 1e-9)
        self.sx, self.sy, self.dep = sx, sy, dep
        self._proj_r, self._proj_u, self._proj_d = r, u, d
        self._proj_k = 1.0 / span
        self.tri_depth = dep[self.tris].mean(axis=1)
        self.draw_order = np.argsort(self.tri_depth)   # 远→近，画家算法

        if self.edges is not None and len(self.edges):
            e0, e1 = self.edges[:, 0], self.edges[:, 1]
            self.ex0, self.ey0 = sx[e0], sy[e0]
            self.ex1, self.ey1 = sx[e1], sy[e1]
            self.edge_depth = (dep[e0] + dep[e1]) * 0.5
        else:
            self.ex0 = self.ey0 = self.ex1 = self.ey1 = np.array([])
            self.edge_depth = np.array([])

    def _apply_limits(self):
        """视图范围 = 投影包围盒 / zoom + pan 偏移。

        注意：zoom / pan_dx / pan_dy 必须在这里统一生效，
        否则滚轮和放大缩小按钮只改了数值、画面却不缩放。
        """
        pad = 0.06
        z = self.zoom if getattr(self, 'zoom', 1.0) > 0 else 1.0
        hx = max(np.ptp(self.sx), 1e-9) * (0.5 + pad) / z + 1e-6
        hy = max(np.ptp(self.sy), 1e-9) * (0.5 + pad) / z + 1e-6
        cx = (self.sx.min() + self.sx.max()) / 2 + self.pan_dx
        cy = (self.sy.min() + self.sy.max()) / 2 + self.pan_dy
        self.ax.set_xlim(cx - hx, cx + hx)
        self.ax.set_ylim(cy - hy, cy + hy)

    def _compute_edge_visibility(self):
        """屏幕空间深度测试：只保留未被面遮挡的几何边。

        未做剔除时，背面和内孔边线会以高 zorder 穿透显示在最前面，
        模型看起来像透明线框，用户会把透过模型的内部线误当成"上表面"而点错面。
        用均匀网格把三角面分桶，每条边只与所在格子的候选面做点内 + 深度比较，
        避免 边数×面数 的全量计算。
        """
        n = len(self.ex0)
        if n == 0 or self.tris is None or self.dep is None:
            self.edge_visible = np.ones(n, dtype=bool)
            return
        t = self.tris
        sx, sy, dep = self.sx, self.sy, self.dep
        ax_, ay_ = sx[t[:, 0]], sy[t[:, 0]]
        bx_, by_ = sx[t[:, 1]], sy[t[:, 1]]
        cx_, cy_ = sx[t[:, 2]], sy[t[:, 2]]
        txmin = np.minimum(np.minimum(ax_, bx_), cx_)
        txmax = np.maximum(np.maximum(ax_, bx_), cx_)
        tymin = np.minimum(np.minimum(ay_, by_), cy_)
        tymax = np.maximum(np.maximum(ay_, by_), cy_)
        tdep = dep[t].mean(axis=1)

        G = 36
        gx0, gy0 = float(sx.min()), float(sy.min())
        dx = (float(sx.max()) - gx0) / G + 1e-9
        dy = (float(sy.max()) - gy0) / G + 1e-9
        grid = [[] for _ in range(G * G)]
        for k in range(len(t)):
            i0 = max(0, min(G - 1, int((txmin[k] - gx0) / dx)))
            i1 = max(0, min(G - 1, int((txmax[k] - gx0) / dx)))
            j0 = max(0, min(G - 1, int((tymin[k] - gy0) / dy)))
            j1 = max(0, min(G - 1, int((tymax[k] - gy0) / dy)))
            for i in range(i0, i1 + 1):
                row = i * G
                for j in range(j0, j1 + 1):
                    grid[row + j].append(k)

        mx = (self.ex0 + self.ex1) * 0.5
        my = (self.ey0 + self.ey1) * 0.5
        md = self.edge_depth
        eps = max(float(np.ptp(dep)) * 1e-4, 1e-4)
        vis = np.ones(n, dtype=bool)
        for e in range(n):
            i = int((mx[e] - gx0) / dx)
            j = int((my[e] - gy0) / dy)
            if i < 0 or i >= G or j < 0 or j >= G:
                continue
            cand = grid[i * G + j]
            if not cand:
                continue
            ca = np.asarray(cand, dtype=int)
            a1, b1, c1 = ax_[ca], bx_[ca], cx_[ca]
            a2, b2, c2 = ay_[ca], by_[ca], cy_[ca]
            x, y = mx[e], my[e]
            o1 = (b1-a1)*(y-a2) - (b2-a2)*(x-a1)
            o2 = (c1-b1)*(y-b2) - (c2-b2)*(x-b1)
            o3 = (a1-c1)*(y-c2) - (a2-c2)*(x-c1)
            inside = ((o1 >= 0) & (o2 >= 0) & (o3 >= 0)) | ((o1 <= 0) & (o2 <= 0) & (o3 <= 0))
            if inside.any() and md[e] < tdep[ca[inside]].max() - eps:
                vis[e] = False

        # 按几何边聚合：一条圆弧/直线在 STEP 里被离散成多段，逐段测中点会让
        # 相邻段可见性翻转，画成断续虚线（实测 19.8% 的几何边内翻转）。
        # 同一 tag 的段只要有一段可见就整条显示（OR），翻转变 0、线框连续。
        # 真实模型可见率 16%→30%，更接近 CATIA 的连续线框观感。
        if getattr(self, 'edge_tags', None) is not None and len(self.edge_tags) == n:
            group_vis = defaultdict(bool)
            for e in range(n):
                if vis[e]:
                    group_vis[int(self.edge_tags[e])] = True
            for e in range(n):
                if group_vis.get(int(self.edge_tags[e]), False):
                    vis[e] = True
        self.edge_visible = vis

    # ---------- 绘制 ----------
    def _clear_artists(self):
        for a in getattr(self, '_edge_artists', []) + getattr(self, '_weld_artists', []):
            try:
                a.remove()
            except Exception:
                pass
        self._edge_artists = []
        self._weld_artists = []

    def _shade_colors(self):
        """按当前视角给面着色，返回 (N,4) 颜色。

        面用 STEP 本色（alpha=1），按每个三角面的 3D 法向做方向光着色，
        还原 CATIA"同色不同面有明暗"的实体感。光源相对相机固定，故旋转时
        明暗会跟随视角变化——这个必须每帧重算，否则旋转会显得"发平/失真"。
        实测真实模型约 2ms，足够逐帧调用。
        """
        base = self.base_colors.copy()
        t = self.tris
        if getattr(self, 'shade', True) and t is not None and len(t):
            p3 = self.points
            v0, v1, v2 = p3[t[:, 0]], p3[t[:, 1]], p3[t[:, 2]]
            n = np.cross(v1 - v0, v2 - v0)
            nn = np.linalg.norm(n, axis=1)
            n = n / np.maximum(nn[:, None], 1e-9)
            L = self._proj_d * 0.6 + self._proj_u * 0.5 + self._proj_r * 0.3
            L = L / np.linalg.norm(L)
            diff = np.abs(n @ L)            # 双面光照：正反面都可见
            shade = 0.55 + 0.45 * diff      # 环境光 0.55 + 漫反射 0.45
            base[:, 0:3] = np.clip(base[:, 0:3] * shade[:, None], 0, 1)
        return base

    def redraw(self):
        if self.points is None:
            return
        self._project()
        self._apply_limits()
        ax = self.ax
        self._clear_artists()
        self._draw_background()

        if self._poly is not None:
            self._poly.remove()
            self._poly = None
        t = self.tris
        verts = np.stack([self.sx[t], self.sy[t]], axis=2)
        base = self._shade_colors()
        hov = np.zeros(len(base), dtype=bool)
        if self.tags is not None:
            for tag, col in self.sel_color.items():
                m = (self.tags == tag)
                base[m, 0:3] = col
                base[m, 3] = 0.98
            if self.hover_enabled and self.hover_tag is not None:
                hov = (self.tags == self.hover_tag)
                base[hov, 0:3] = np.clip(base[hov, 0:3] * 0.55 +
                                         np.array([1.0, 0.85, 0.1]) * 0.45, 0, 1)
                base[hov, 3] = 1.0
        # 面片描边用【与面同色】而非 'none' 或深色：
        #  - 深色描边：一个大圆盘 2000+ 三角片描深色边，铺满零件成假三角线框（失真），
        #    且假线被误当几何边去点焊缝→选不中；
        #  - edgecolors='none' + antialiased=True：相邻三角片缝隙透出背景色，浅背景下
        #    同样是密集假三角网格，误导点选。
        #  - 同色描边(0.5px)填住缝隙，表面干净，且不会引入假线。选中/悬停仍只靠面颜色。
        # 几何边线框由下面独立的 LineCollection 专职绘制，与面片彻底分开。
        face_cols = base[self.draw_order]
        poly = PolyCollection(
            [verts[i] for i in self.draw_order],
            facecolors=face_cols, edgecolors=face_cols,
            linewidths=0.5, antialiased=True, closed=True, zorder=1,
        )
        ax.add_collection(poly)
        self._poly = poly

        # 几何线框：正常模式只画未被面遮挡的可见边（避免透明线框感）；
        # 焊缝模式画【全部】几何边——用户要选的焊缝常是面交线，深度判定会把它
        # 误判为隐藏而画不出来，导致"看得见的选不中、选中的看不见"。焊缝模式
        # 下全部画出、加粗加深，像 CATIA 线框一样每条都能看到并点中。
        if len(self.ex0):
            self._compute_edge_visibility()
            vis = getattr(self, 'edge_visible', None)
            if vis is None or len(vis) != len(self.ex0):
                vis = np.ones(len(self.ex0), dtype=bool)
            weld = self.weld_pick_active
            drawn = np.ones(len(self.ex0), dtype=bool) if weld else vis
            segs = np.stack([np.column_stack([self.ex0[drawn], self.ey0[drawn]]),
                             np.column_stack([self.ex1[drawn], self.ey1[drawn]])], axis=1)
            if weld:
                # 可见边深、被遮挡边浅，既保证都能看到/点到，又不至于全黑乱线
                ev = vis[drawn]
                cols = np.where(ev[:, None],
                                np.array([0.10, 0.12, 0.16, 0.95]),
                                np.array([0.45, 0.48, 0.55, 0.55]))
                lc = LineCollection(segs, colors=cols, linewidths=1.6,
                                    antialiased=True, zorder=5)
            else:
                lc = LineCollection(segs, colors=[(0.08, 0.09, 0.12, 0.55)],
                                    linewidths=0.4, antialiased=True, zorder=5)
            ax.add_collection(lc)
            self._edge_artists.append(lc)

            drawn_idx = np.where(drawn)[0]
            if self.selected_weld_edges:
                m = np.isin(self.edge_tags[drawn_idx], list(self.selected_weld_edges))
                if m.any():
                    lc_sel = LineCollection(segs[m], colors=[(1.0, 0.42, 0.02, 0.95)],
                                            linewidths=3.0, antialiased=True, zorder=6)
                    ax.add_collection(lc_sel)
                    self._edge_artists.append(lc_sel)
            if weld and self.hover_edge_tag is not None:
                m = (self.edge_tags[drawn_idx] == self.hover_edge_tag)
                if m.any():
                    lc_hov = LineCollection(segs[m], colors=[(1.0, 0.85, 0.0, 1.0)],
                                            linewidths=5.0, antialiased=True, zorder=7)
                    ax.add_collection(lc_hov)
                    self._edge_artists.append(lc_hov)

        # 点豁免球：正交投影下球=圆
        for zone in self.weld_zones:
            c = np.asarray(zone[:3], float)
            r = float(zone[3])
            pc = c - self.center
            xc = pc @ self._proj_r * self._proj_k
            yc = pc @ self._proj_u * self._proj_k
            circ = plt.Circle((xc, yc), r * self._proj_k,
                              facecolor=(1.0, 0.35, 0.0, 0.18),
                              edgecolor=(1.0, 0.35, 0.0, 0.8),
                              linewidth=1.6, linestyle='--', zorder=8)
            ax.add_patch(circ)
            self._weld_artists.append(circ)
        self.draw_idle()

    def _redraw_nav(self, hide_edges=False):
        """导航拖动中的轻量重绘：重投影 + 原地更新几何 + 重算光照。

        完整 redraw() 在真实模型上约 197ms（边遮挡测试独占 ~87ms），逐帧调用会顿挫。
        拖动只改相机/视图、不改几何，走这里：
          - _project() 重投影，画面才会真的随 azim/elev 转动；
          - set_verts 原地改面顶点，不销毁重建 artist（~7ms）；
          - 每帧重算光照 _shade_colors（~2ms），明暗跟随视角，消除"发平/失真"；
          - 旋转(hide_edges=True)时隐藏细边线：旧可见性 mask 配新投影会错位、
            看起来像穿透乱线；拖动期间用纯着色实体，松手后完整 redraw 恢复精确边线。
            这是 CATIA/UG 等 CAD 通用的"拖动降质、停下细化"策略。
        """
        if self.points is None or self._poly is None:
            self.draw_idle()
            return
        self._project()
        self._apply_limits()
        t = self.tris
        verts = np.stack([self.sx[t], self.sy[t]], axis=2)
        self._poly.set_verts(verts[self.draw_order])
        # 光照必须每帧重算：否则旋转时明暗停在旧视角，画面显得失真。
        base = self._shade_colors()
        # 选中/悬停面颜色叠加（与 redraw 一致），避免拖动时高亮丢失。
        if self.tags is not None:
            for tag, col in self.sel_color.items():
                m = (self.tags == tag)
                base[m, 0:3] = col
                base[m, 3] = 0.98
        self._poly.set_facecolors(base[self.draw_order])
        # 描边色必须与填充色同步：Polygon 用"与面同色"的 0.5px 描边填三角缝隙，
        # 若只更新填充不更新描边，旋转时两者颜色脱节，成千上万个三角缝隙就会
        # 显出来变成满屏假网格（用户拖动时看到的网格线即此原因）。
        self._poly.set_edgecolors(base[self.draw_order])
        # 拖动旋转时隐藏边线，避免旧可见性 mask 与新投影错位造成的乱线。
        for a in getattr(self, '_edge_artists', []):
            a.set_visible(not hide_edges)
        self.draw_idle()

    def set_selected_colors(self, sel_color):
        self.sel_color = dict(sel_color)
        self.redraw()

    def set_weld_zones(self, zones):
        self.weld_zones = [list(z) for z in zones]
        self.redraw()

    def set_weld_edges(self, tags):
        self.selected_weld_edges = {int(x) for x in tags}
        self.redraw()

    def set_weld_mode(self, active):
        active = bool(active)
        if active == self.weld_pick_active:
            return
        self.weld_pick_active = active
        if not active:
            self.hover_edge_tag = None
        self.redraw()

    def set_hover(self, tag):
        if tag == self.hover_tag:
            return
        self.hover_tag = tag
        if self.hover_enabled:
            self.redraw()
        if self.on_hover:
            self.on_hover(tag)

    def set_hover_edge(self, tag):
        if tag == self.hover_edge_tag:
            return
        self.hover_edge_tag = tag
        self.redraw()
        if self.on_hover_edge:
            self.on_hover_edge(tag, self.edge_lengths.get(tag, 0.0) if tag is not None else 0.0)

    # ---------- 拾取 ----------
    def _data_xy(self, px, py):
        try:
            return self.ax.transData.inverted().transform((px, py))
        except Exception:
            return None

    def _pick_detail(self, px, py, tol_px=7.0):
        """返回 (tag, tri_idx, bary(w0,w1,w2)) 或 None。"""
        if self.sx is None:
            return None
        xy = self._data_xy(px, py)
        if xy is None:
            return None
        x, y = xy
        t = self.tris
        ax_, ay_ = self.sx[t[:, 0]], self.sy[t[:, 0]]
        bx_, by_ = self.sx[t[:, 1]], self.sy[t[:, 1]]
        cx_, cy_ = self.sx[t[:, 2]], self.sy[t[:, 2]]

        def orient(px0, py0, px1, py1, px2, py2):
            return (px1-px0)*(py2-py0) - (py1-py0)*(px2-px0)

        o1 = orient(ax_, ay_, bx_, by_, x, y)
        o2 = orient(bx_, by_, cx_, cy_, x, y)
        o3 = orient(cx_, cy_, ax_, ay_, x, y)
        inside = ((o1 >= 0) & (o2 >= 0) & (o3 >= 0)) | ((o1 <= 0) & (o2 <= 0) & (o3 <= 0))
        scale = self.ax.transData.transform((1, 0))[0] - self.ax.transData.transform((0, 0))[0]
        tol = abs(tol_px / (scale if scale else 1.0))

        def seg(px0, py0, px1, py1):
            dx, dy = px1-px0, py1-py0
            L = dx*dx + dy*dy
            tt = np.clip(np.where(L > 1e-18, ((x-px0)*dx + (y-py0)*dy)/L, 0.0), 0, 1)
            return np.hypot(x-(px0+tt*dx), y-(py0+tt*dy))

        dist = np.minimum.reduce([seg(ax_, ay_, bx_, by_),
                                  seg(bx_, by_, cx_, cy_),
                                  seg(cx_, cy_, ax_, ay_)])
        dist = np.where(inside, 0.0, dist)
        cand = np.where(dist <= tol)[0]
        if cand.size == 0:
            return None
        best = cand[np.argmax(self.tri_depth[cand])]
        a, b, c = (ax_[best], ay_[best]), (bx_[best], by_[best]), (cx_[best], cy_[best])
        area = orient(a[0], a[1], b[0], b[1], c[0], c[1])
        if abs(area) < 1e-18:
            w = np.array([1/3, 1/3, 1/3])
        else:
            w0 = orient(b[0], b[1], c[0], c[1], x, y)/area
            w1 = orient(c[0], c[1], a[0], a[1], x, y)/area
            w2 = 1.0 - w0 - w1
            w = np.clip(np.array([w0, w1, w2]), 0, 1)
            w = w/w.sum()
        return int(self.tags[best]), int(best), w

    def _pick_at(self, px, py, tol_px=7.0):
        det = self._pick_detail(px, py, tol_px)
        return det[0] if det else None

    def _seg_dist_t(self, x, y, x0, y0, x1, y1):
        dx, dy = x1-x0, y1-y0
        L = dx*dx + dy*dy
        tt = np.clip(np.where(L > 1e-18, ((x-x0)*dx + (y-y0)*dy)/L, 0.0), 0, 1)
        return np.hypot(x-(x0+tt*dx), y-(y0+tt*dy)), tt

    def _pick_edge_detail(self, px, py, tol_px=16.0, strict_depth=True):
        """返回最近几何边信息，或 None。

        strict_depth=True 时用面深度剔除背面边；焊缝选择时传 False——
        工程模型的边多为面交线，深度与相邻面几乎相等，深度剔除会把大量
        正面边误杀（实测选对率仅 67%，关掉后 100%）。
        """
        if self.edges is None or not len(self.edges):
            return None
        xy = self._data_xy(px, py)
        if xy is None:
            return None
        x, y = xy
        dist, tt = self._seg_dist_t(x, y, self.ex0, self.ey0, self.ex1, self.ey1)
        scale = self.ax.transData.transform((1, 0))[0] - self.ax.transData.transform((0, 0))[0]
        tol = abs(tol_px / (scale if scale else 1.0))
        cand = np.where(dist <= tol)[0]
        if cand.size == 0:
            return None

        # 深度剔除：背面边线不应抢先被选中。
        # 但工程模型的边多为面交线，深度与相邻面几乎相等，实测该剔除会把 33%
        # 的正面边误杀（点 A 边却选到旁边的 B 边）。焊缝选择走 strict_depth=False
        # 跳过它，选对率 67%→100%；选面等其它用途仍保留。
        if strict_depth:
            det = self._pick_detail(px, py, tol_px=14)
            if det is not None and self.dep is not None:
                _, best_tri, w = det
                face_depth = float(np.dot(np.asarray(w, float),
                                          self.dep[self.tris[best_tri]]))
                eps = max(0.5, float(np.ptp(self.dep))*0.002)
                keep = cand[self.edge_depth[cand] >= face_depth - eps]
                if keep.size:
                    cand = keep

        best = int(cand[np.argmin(dist[cand])])
        tag = int(self.edge_tags[best])
        t = float(np.clip(tt[best], 0.0, 1.0))
        i0, i1 = int(self.edges[best, 0]), int(self.edges[best, 1])
        p3 = self.points[i0]*(1.0-t) + self.points[i1]*t
        segs = [(self.points[i], self.points[j]) for i, j in self.edge_groups[tag]]
        return dict(tag=tag, point=p3, t=t, segments=segs,
                    length=self.edge_lengths.get(tag, 0.0))

    def point_from_screen(self, px, py):
        """由屏幕点击反算三维模型坐标（命中三角面按重心插值）。"""
        det = self._pick_detail(px, py, tol_px=10)
        if not det:
            return None
        _, best, w = det
        p3 = self.points[self.tris[best]]
        w = np.ascontiguousarray(w, dtype=float)
        return np.einsum('ij,i->j', p3, w)

    # ---------- 事件 ----------
    def _in_axes(self, event):
        return event.inaxes is self.ax

    def _buttons(self):
        """当前按住的 Qt 鼠标键位掩码（含组合），例如中键+右键。"""
        return int(getattr(self, '_btn_state', 0) or 0)

    @staticmethod
    def _enum_val(e):
        # Qt5 的枚举可直接 int；Qt6/PySide6 必须取 .value（int(e) 会抛 TypeError）
        try:
            return int(e)
        except TypeError:
            return int(e.value)

    @classmethod
    def _flags_val(cls, f):
        """把 QFlags<MouseButton>（event.buttons()）转成整数位掩码。
        PySide6 下 QFlags 没有 __int__，只能用 .value。"""
        return cls._enum_val(f)

    def _mid_down(self):
        return bool(self._buttons() & self._enum_val(Qt.MiddleButton))

    def _right_down(self):
        return bool(self._buttons() & self._enum_val(Qt.RightButton))

    def _on_press(self, event):
        if not self._in_axes(event):
            return
        # 中键按住期间再按右键：立即锁定为"旋转模式"。
        # 不能只靠 motion 里读组合键位——Windows 按住中键会触发系统自动滚动，
        # 右键位在 motion 中可能丢失，导致旋转失效。用 press 事件锁定最可靠。
        if event.button == 3 and self._mid_down() and self._drag and self._drag.get('mode') == 'nav':
            self._drag['nav'] = 'rotate'
            self._drag['rotated'] = False
            return
        # 中键按下：进入导航，默认平移
        if event.button == 2:
            self._drag = dict(mode='nav', nav='pan',
                              x0=event.x, y0=event.y, last_x=event.x, last_y=event.y,
                              e0=self.elev, a0=self.azim, z0=self.zoom,
                              pan_dx0=self.pan_dx, pan_dy0=self.pan_dy,
                              zoom_y0=event.y, zoom_z0=self.zoom)
            self._pressed = True
            return
        # 左键（且未按中键）= 选面；单独右键不导航
        if event.button == 1 and not self._mid_down():
            self._drag = dict(mode='select', x0=event.x, y0=event.y,
                              last_x=event.x, last_y=event.y,
                              e0=self.elev, a0=self.azim, z0=self.zoom,
                              pan_dx0=self.pan_dx, pan_dy0=self.pan_dy)
            self._pressed = True

    def _on_motion(self, event):
        d = self._drag
        if d and d.get('mode') == 'nav':
            # 拖拽过程中即使指针短暂移出 axes 也继续导航
            mid = self._mid_down()
            right = self._right_down()
            if not mid:
                # 中键松开了，结束导航
                self._drag = None
                self._pressed = False
                return
            d['last_x'], d['last_y'] = event.x, event.y
            if d.get('nav') == 'rotate' or right:
                # 中键 + 右键按住不放 + 移动 = 旋转
                # 以 press 时锁定的 nav=='rotate' 为准；right 位作为兜底。
                d['rotated'] = True
                self.azim = d['a0'] - (event.x - d['x0']) * 0.45
                # mpl 的 y 向上增大。上移要让模型往屏幕内转(仰视/看到底面)，
                # 故 elev 取负号（与平移 pan_dy 同样的符号处理）；下移看到顶面。
                self.elev = float(np.clip(d['e0'] - (event.y - d['y0']) * 0.45, -85, 85))
                # 必须重新投影：只 draw_idle 不改 sx/sy，画面不会真的转。
                # 旋转时隐藏边线（旧 mask 会错位）+ 每帧重算光照，松手后完整 redraw 恢复。
                self._redraw_nav(hide_edges=True)
            elif d.get('nav') == 'zoom':
                # 中键按住 + 右键点一下松开(切到 zoom 档) + 移动 = 缩放
                # mpl 的 y 向上增大：鼠标上移(event.y 增大)=放大，故指数取正
                self.zoom = float(np.clip(d['zoom_z0'] * (1.012 ** ((event.y - d['zoom_y0']))), 0.25, 12.0))
                self._apply_limits()
                self.draw_idle()
            else:
                # 仅中键按住 + 移动 = 上下左右平移
                scale = (self.ax.transData.transform((1, 0))[0]
                         - self.ax.transData.transform((0, 0))[0])
                if scale:
                    self.pan_dx = d['pan_dx0'] - (event.x - d['x0']) / scale
                    # mpl 的 y 向上为正：鼠标上移(event.y 增大)要让画面跟着上移，
                    # 视图中心须下移，故取负号（与左右手感一致）。
                    self.pan_dy = d['pan_dy0'] - (event.y - d['y0']) / scale
                self._apply_limits()
                self.draw_idle()
            return
        if not self._in_axes(event):
            if self.hover_tag is not None:
                self.set_hover(None)
            if self.hover_edge_tag is not None:
                self.set_hover_edge(None)
            return
        if self.weld_pick_active:
            ed = self._pick_edge_detail(event.x, event.y, tol_px=20, strict_depth=False)
            self.set_hover_edge(ed['tag'] if ed else None)
            self.set_hover(None)
        else:
            self.set_hover_edge(None)
            self.set_hover(self._pick_at(event.x, event.y))

    def _on_release(self, event):
        if not self._drag:
            return
        d = self._drag
        mode = d['mode']
        # 中键按住时松开右键 = 切到缩放档，继续保留拖拽（不结束导航）
        if mode == 'nav' and event.button == 3 and self._mid_down():
            d['nav'] = 'zoom'
            d['zoom_y0'] = event.y
            d['zoom_z0'] = self.zoom
            return
        moved = math.hypot(event.x-d['x0'], event.y-d['y0'])
        self._drag = None
        self._pressed = False
        if mode == 'nav' and d.get('rotated'):
            # 旋转松手：做一次完整重绘，修正拖动时沿用的边遮挡与光照
            self.redraw()
        if mode != 'select' or moved >= 4:
            return
        if self.weld_pick_active and self.on_weld_pick:
            ed = self._pick_edge_detail(event.x, event.y, tol_px=20, strict_depth=False)
            if ed is not None:
                self.on_weld_pick(ed['point'], event.x, event.y, ed)
            else:
                p3 = self.point_from_screen(event.x, event.y)
                if p3 is not None:
                    self.on_weld_pick(p3, event.x, event.y, None)
            return
        tag = self._pick_at(event.x, event.y, tol_px=8)
        if tag is not None and self.on_pick:
            self.on_pick(tag, event.x, event.y)

    def _on_scroll(self, event):
        if not self._in_axes(event):
            return
        step = event.step if hasattr(event, 'step') and event.step else (1 if event.button == 'up' else -1)
        # 记录缩放前光标下的数据点；缩放后补偿 pan，使该点保持在光标处（CATIA 习惯）
        before = self._data_xy(event.x, event.y)
        self.zoom = float(np.clip(self.zoom * (1.15 ** step), 0.25, 12.0))
        self._apply_limits()
        if before is not None:
            after = self._data_xy(event.x, event.y)
            if after is not None:
                self.pan_dx += before[0] - after[0]
                self.pan_dy += before[1] - after[1]
                self._apply_limits()
        self.draw_idle()

    # 供外部按钮调用
    def zoom_in(self):
        self.zoom = float(np.clip(self.zoom * 1.3, 0.25, 12.0))
        self._project(); self._apply_limits(); self.draw_idle()

    def zoom_out(self):
        self.zoom = float(np.clip(self.zoom / 1.3, 0.25, 12.0))
        self._project(); self._apply_limits(); self.draw_idle()

    def rotate(self, dazim=0.0, delev=0.0):
        self.azim += dazim
        self.elev = float(np.clip(self.elev + delev, -85, 85))
        self.redraw()
