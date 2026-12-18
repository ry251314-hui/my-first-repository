# -*- coding: utf-8 -*-
"""通用应力分析工具 - 桌面 GUI (PySide6)
流程：选 STEP → 解析选面（三维点选/颜色/自动） → 填参数 → 运行 → 看结果 → 出报告。
"""
import os, sys, threading, traceback, subprocess
import numpy as np
from PySide6.QtCore import Qt, QObject, Signal, QTimer, QPoint
from PySide6.QtWidgets import (
    QApplication, QWidget, QLabel, QLineEdit, QPushButton, QFileDialog,
    QVBoxLayout, QHBoxLayout, QGridLayout, QGroupBox, QTableWidget,
    QTableWidgetItem, QTextEdit, QCheckBox, QMessageBox, QAbstractItemView,
    QProgressBar, QSplitter, QColorDialog, QRadioButton, QToolTip, QComboBox
)
from PySide6.QtGui import QFont, QColor

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import core
import report_gen
import materials
from viewer3d import ModelViewer
try:
    import catia_cae  # CATIA 原生 CAE 对标（需本机 CATIA 已就绪）
except Exception:     # noqa: BLE001 - 缺 pywin32 或非 Windows 时不影响主工具
    catia_cae = None

DEFAULT_OUT = os.path.join(HERE, 'results')
CATIA_ARCHIVE = os.path.join(DEFAULT_OUT, 'catia_analysis_archive.CATAnalysis')
EDGE = r'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe'


class Signals(QObject):
    progress = Signal(str)
    done = Signal(object, object, object)
    failed = Signal(str)
    catia_done = Signal(list, str, str)   # cmp_rows, json_path, csv_path
    catia_failed = Signal(str)             # CATIA 对标失败：err（与自研分析失败分开，避免按钮状态串台）
    catia_need_cloud = Signal(str, str)    # 提示用户去 CATIA 点云图：doc_name, tip


class App(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle('通用应力分析工具  ·  线弹性静力 FEA')
        self.resize(1280, 860)
        self.faces_info = None
        self.results = self.meta = self.mesh = self.cfg = None
        self.running = False
        self.fix_set, self.load_set = set(), set()
        self.fix_color = (255, 0, 0)
        self.load_color = (0, 0, 255)
        self.pick_mode = 'fix'
        self.weld_zones = []   # [(x,y,z,r), ...] 点豁免球
        self.weld_lines = []   # [(x1,y1,z1,x2,y2,z2,r), ...] 线豁免胶囊
        self.weld_history = [] # 每次点选一条记录，便于撤销
        self.signals = Signals()
        self.signals.progress.connect(self.on_progress)
        self.signals.done.connect(self.on_done)
        self.signals.failed.connect(self.on_failed)
        self.signals.catia_done.connect(self.on_catia_done)
        self.signals.catia_failed.connect(self.on_catia_failed)
        self.signals.catia_need_cloud.connect(self.on_catia_need_cloud)
        self._catia_cloud_event = threading.Event()   # 后台等用户点云图完成
        self._hover_timer = QTimer(self); self._hover_timer.setSingleShot(True)
        self._build_ui()

    def _build_ui(self):
        root = QVBoxLayout(self)

        top = QHBoxLayout()
        top.addWidget(QLabel('STEP 文件：'))
        self.ed_step = QLineEdit(); top.addWidget(self.ed_step, 1)
        b_browse = QPushButton('浏览…'); b_browse.clicked.connect(self.pick_step); top.addWidget(b_browse)
        b_parse = QPushButton('① 解析几何'); b_parse.clicked.connect(self.parse_step); top.addWidget(b_parse)
        root.addLayout(top)

        split = QSplitter(Qt.Horizontal)
        left = QWidget(); lv = QVBoxLayout(left)
        right = QWidget(); rv = QVBoxLayout(right)
        split.addWidget(left); split.addWidget(right)
        split.setStretchFactor(0, 3); split.setStretchFactor(1, 2)
        root.addWidget(split, 1)

        # ==== 左：选面 + 参数 ====
        gb_face = QGroupBox('① 选择约束面 / 加载面（三维点选 / 颜色 / 列表勾选，可多选）')
        gl = QVBoxLayout(gb_face)
        gl.addWidget(QLabel('固定面 = 与机架刚性连接的端面；加载面 = 承受外载的端面。'))
        self.face_tbl = QTableWidget(0, 6)
        self.face_tbl.setHorizontalHeaderLabels(['固定', '加载', '面ID', '面积mm²', '中心(X,Y,Z)', '法向'])
        self.face_tbl.setMaximumHeight(150)
        self.face_tbl.horizontalHeader().setStretchLastSection(True)
        self.face_tbl.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.face_tbl.cellClicked.connect(self.on_face_click)
        gl.addWidget(self.face_tbl)
        row_face = QHBoxLayout()
        b_auto = QPushButton('按本部件约定自动选面'); b_auto.clicked.connect(self.auto_pick_faces)
        b_auto.setToolTip('RB 圆形法兰端面(X≈2483)固定，抓手安装面(Z=1593.5)加载')
        b_clear = QPushButton('清空选择'); b_clear.clicked.connect(self.clear_faces)
        row_face.addWidget(b_auto); row_face.addStretch(1); row_face.addWidget(b_clear)
        gl.addLayout(row_face)
        lv.addWidget(gb_face)

        gb_par = QGroupBox('② 分析参数')
        parlay = QVBoxLayout(gb_par)

        # 材质下拉：选常用材料后自动填 E/ν/ρ/许用应力
        matrow = QHBoxLayout()
        matrow.addWidget(QLabel('常用材质：'))
        self.cmb_mat = QComboBox()
        self.cmb_mat.addItem('（自定义，不自动填充）')
        for name in materials.MATERIALS:
            self.cmb_mat.addItem(name)
        self.cmb_mat.setCurrentText(materials.DEFAULT_MATERIAL)
        matrow.addWidget(self.cmb_mat, 1)
        self.lbl_mat_hint = QLabel('')
        self.lbl_mat_hint.setStyleSheet('color:#666;')
        self.lbl_mat_hint.setWordWrap(True)
        matrow.addWidget(self.lbl_mat_hint, 2)
        parlay.addLayout(matrow)

        pgrid = QGridLayout()
        # 网格尺寸 + 误差上限（带约束提示）
        self.ed = {}
        meshrow = QHBoxLayout()
        meshrow.addWidget(QLabel('网格尺寸 mm：'))
        self.ed['mesh_size'] = QLineEdit('9'); self.ed['mesh_size'].setMaximumWidth(70)
        meshrow.addWidget(self.ed['mesh_size'])
        meshrow.addWidget(QLabel('→ 建议'))
        self.lbl_mesh_hint = QLabel('解析几何后给出建议')
        self.lbl_mesh_hint.setStyleSheet('color:#B24A00;')
        meshrow.addWidget(self.lbl_mesh_hint, 1)
        meshrow.addWidget(QLabel('误差上限 %：'))
        self.ed['error_limit'] = QLineEdit('20'); self.ed['error_limit'].setMaximumWidth(50)
        self.ed['error_limit'].setToolTip('对标 CATIA Global Error Rate，超过即提示细化网格；一般 ≤20%')
        meshrow.addWidget(self.ed['error_limit'])
        parlay.addLayout(meshrow)

        pg = pgrid
        fields = [
            ('弹性模量 E MPa', 'E', '206000'), ('泊松比 ν', 'NU', '0.3'),
            ('密度 kg/m³', 'rho', '7850'), ('焊接件自重 kg', 'mass_arm', '27'),
            ('外加载荷 kg', 'mass_load', '200'), ('许用应力 MPa', 'allow_stress', '50'),
            ('位移限值 mm', 'allow_disp', '0.2'),
        ]
        for i, (label, key, default) in enumerate(fields):
            r, c = divmod(i, 4)
            pg.addWidget(QLabel(label), r, c*2)
            e = QLineEdit(default); pg.addWidget(e, r, c*2+1)
            self.ed[key] = e
        parlay.addLayout(pgrid)
        # 信号在 self.ed 建好后再连接，并用默认值初始化一次
        self.cmb_mat.currentTextChanged.connect(self.on_material_selected)
        self.on_material_selected(self.cmb_mat.currentText())
        lv.addWidget(gb_par)

        gb_dir = QGroupBox('载荷方向（可多选）')
        dl = QHBoxLayout(gb_dir)
        self.dir_cb = {}
        dirs = [('+X', 'P_X', [1, 0, 0]), ('-X', 'C_axialX', [-1, 0, 0]),
                ('+Y', 'P_Y', [0, 1, 0]), ('-Y', 'B_sideY', [0, -1, 0]),
                ('+Z', 'P_Z', [0, 0, 1]), ('-Z', 'A_downZ', [0, 0, -1])]
        self.DIRS = {k: v for _, k, v in dirs}
        for label, key, vec in dirs:
            cb = QCheckBox(label)
            cb.setChecked(key in ('A_downZ', 'B_sideY', 'C_axialX'))
            dl.addWidget(cb); self.dir_cb[key] = cb
        lv.addWidget(gb_dir)

        misc = QHBoxLayout()
        misc.addWidget(QLabel('g 倍率(逗号分隔)：'))
        self.ed_g = QLineEdit('2,3'); misc.addWidget(self.ed_g)
        misc.addWidget(QLabel('奇异区排除 mm：'))
        self.ed_fx = QLineEdit('15'); self.ed_fx.setToolTip('自动排除固定端该距离内的应力奇异单元')
        misc.addWidget(self.ed_fx)
        lv.addLayout(misc)

        runrow = QHBoxLayout()
        self.btn_run = QPushButton('② / ④ 开始分析'); self.btn_run.clicked.connect(self.run)
        self.btn_run.setStyleSheet('background:#2E75B6;color:white;font-weight:bold;padding:6px;')
        runrow.addWidget(self.btn_run)
        self.btn_catia = QPushButton('⑤ CATIA 对标')
        self.btn_catia.clicked.connect(self.run_catia_compare)
        self.btn_catia.setToolTip('需先在 CATIA 里手工准备好分析文档（合并实体/发布面/材料/体力/云图），'
                                  '再按与自研相同参数跑 CATIA 原生静力并出对标表')
        runrow.addWidget(self.btn_catia)
        self.progress = QProgressBar(); self.progress.setRange(0, 0); self.progress.hide()
        runrow.addWidget(self.progress, 1)
        self.lbl_status = QLabel(''); runrow.addWidget(self.lbl_status)
        lv.addLayout(runrow)

        # CATIA 分析档案：点云图后存一份，以后直接打开复用，不必重建
        archrow = QHBoxLayout()
        b_save_arch = QPushButton('存档(CATIA)'); b_save_arch.clicked.connect(self.save_catia_archive)
        b_save_arch.setToolTip('在 CATIA 点出两个云图后，把当前分析文档存成档案；以后可直接打开复用')
        b_open_arch = QPushButton('打开档案'); b_open_arch.clicked.connect(self.open_catia_archive)
        b_open_arch.setToolTip('打开已存的 CATIA 分析档案，直接跑对标/截图，无需重建和重点云图')
        archrow.addWidget(b_save_arch); archrow.addWidget(b_open_arch); archrow.addStretch(1)
        lv.addLayout(archrow)

        # ==== 右：三维预览 ====
        gb_prev = QGroupBox('③ 三维预览 / 点面指派')
        pvlay = QVBoxLayout(gb_prev)

        self.viewer = ModelViewer(self)
        self.viewer.setMinimumHeight(360)
        self.viewer.on_pick = self.on_viewer_pick
        self.viewer.on_weld_pick = self.on_weld_pick
        self.viewer.on_hover = self.on_viewer_hover
        self.viewer.on_hover_edge = self.on_viewer_hover_edge
        pvlay.addWidget(self.viewer, 1)

        # 视图控制
        vt = QHBoxLayout()
        b_zin = QPushButton('放大 +'); b_zin.clicked.connect(self.viewer.zoom_in)
        b_zout = QPushButton('缩小 −'); b_zout.clicked.connect(self.viewer.zoom_out)
        # reset_view(redraw=True) 有默认参数：clicked 会把 checked=False 传进去变成 redraw=False，
        # 数值复位但画面不刷新。用 lambda 包裹确保走默认 redraw=True。
        b_reset = QPushButton('复位视角'); b_reset.clicked.connect(lambda: self.viewer.reset_view())
        b_rotl = QPushButton('↺ 左转'); b_rotl.clicked.connect(lambda: self.viewer.rotate(dazim=15))
        b_rotr = QPushButton('右转 ↻'); b_rotr.clicked.connect(lambda: self.viewer.rotate(dazim=-15))
        for b in (b_zin, b_zout, b_reset, b_rotl, b_rotr):
            vt.addWidget(b)
        pvlay.addLayout(vt)

        # 背景色 / 着色切换
        vt2 = QHBoxLayout()
        vt2.addWidget(QLabel('背景/外观：'))
        self.cmb_bg = QComboBox()
        for key, (label, _, _) in self.viewer.BG_MODE.items():
            self.cmb_bg.addItem(label, key)
        self.cmb_bg.setCurrentIndex(0)
        self.cmb_bg.currentIndexChanged.connect(self.on_bg_changed)
        vt2.addWidget(self.cmb_bg)
        self.chk_shade = QCheckBox('实体着色')
        self.chk_shade.setChecked(True)
        self.chk_shade.setToolTip('按面法向做方向光着色，还原 CATIA 立体感；关闭则显示纯色')
        self.chk_shade.toggled.connect(self.on_shade_changed)
        vt2.addWidget(self.chk_shade)
        vt2.addStretch(1)
        pvlay.addLayout(vt2)
        pvlay.addWidget(QLabel('中键+移动=平移 · 中键+点一下右键松开后移动=缩放(上放大) · 中键+右键按住移动=旋转（CATIA习惯） · 左键单击=选面/选线'))

        # 点选模式 + 悬停提示
        mrow = QHBoxLayout()
        self.rb_fix = QRadioButton('单击设为固定面'); self.rb_fix.setChecked(True)
        self.rb_load = QRadioButton('单击设为加载面')
        self.rb_weld = QRadioButton('单击设焊缝豁免线/点')
        self.rb_fix.toggled.connect(lambda c: self.set_pick_mode('fix', c))
        self.rb_load.toggled.connect(lambda c: self.set_pick_mode('load', c))
        self.rb_weld.toggled.connect(lambda c: self.set_pick_mode('weld', c))
        mrow.addWidget(self.rb_fix); mrow.addWidget(self.rb_load); mrow.addWidget(self.rb_weld)
        mrow.addStretch(1)
        pvlay.addLayout(mrow)
        self.lbl_hover = QLabel('悬停：—')
        self.lbl_hover.setStyleSheet('color:#555;')
        pvlay.addWidget(self.lbl_hover)

        # 焊缝豁免区管理
        wrow = QHBoxLayout()
        wrow.addWidget(QLabel('焊缝豁免半径 mm：'))
        self.ed_weld_r = QLineEdit('15'); self.ed_weld_r.setMaximumWidth(50)
        self.ed_weld_r.setToolTip('焊缝处实际已补焊填平，局部高应力为几何奇点；此半径内单元不计入判定')
        wrow.addWidget(self.ed_weld_r)
        self.lbl_weld = QLabel('豁免：点0 / 线0')
        self.lbl_weld.setStyleSheet('color:#C55A11;')
        wrow.addWidget(self.lbl_weld, 1)
        b_weld_undo = QPushButton('撤销上次'); b_weld_undo.clicked.connect(self.undo_weld)
        b_weld_clear = QPushButton('清空豁免'); b_weld_clear.clicked.connect(self.clear_weld)
        wrow.addWidget(b_weld_undo); wrow.addWidget(b_weld_clear)
        pvlay.addLayout(wrow)
        pvlay.addWidget(QLabel('焊缝奇点处理：选"单击设焊缝豁免线/点"，线框高亮后点中焊缝边线即按整条边豁免；点不中线时回退为豁免球。再次点击同一条边/同一区域可取消该处豁免。'))

        # 颜色选面
        crow = QHBoxLayout()
        self.btn_fix_color = QPushButton('固定色：红'); self.btn_fix_color.clicked.connect(lambda: self.pick_color('fix'))
        self.btn_load_color = QPushButton('加载色：蓝'); self.btn_load_color.clicked.connect(lambda: self.pick_color('load'))
        b_by_color = QPushButton('按颜色自动选面'); b_by_color.clicked.connect(self.select_by_color)
        crow.addWidget(self.btn_fix_color); crow.addWidget(self.btn_load_color); crow.addWidget(b_by_color)
        pvlay.addLayout(crow)
        rv.addWidget(gb_prev)

        rv.addWidget(QLabel('运行日志'))
        self.log = QTextEdit(); self.log.setReadOnly(True)
        self.log.setFont(QFont('Consolas', 9))
        rv.addWidget(self.log, 1)
        rv.addWidget(QLabel('计算结果'))
        self.res_tbl = QTableWidget(0, 8)
        self.res_tbl.setHorizontalHeaderLabels(['工况', 'g', '峰值MPa', '工程MPa', '位移mm', '安全系数', '网格误差率', '判定'])
        hh = self.res_tbl.horizontalHeader()
        for ci in range(8):
            hh.setSectionResizeMode(ci, hh.ResizeMode.Stretch)
        rv.addWidget(self.res_tbl)
        brow = QHBoxLayout()
        b_rep = QPushButton('③ 生成报告(HTML+PDF)'); b_rep.clicked.connect(self.make_report)
        b_catia_rep = QPushButton('⑥ CATIA 报告'); b_catia_rep.clicked.connect(self.make_catia_report)
        b_catia_rep.setToolTip('由 CATIA 原生计算结果生成独立报告（含应力/变形云图），需先做过 CATIA 对标')
        b_dir = QPushButton('打开结果目录'); b_dir.clicked.connect(self.open_outdir)
        brow.addWidget(b_rep); brow.addWidget(b_catia_rep); brow.addWidget(b_dir)
        rv.addLayout(brow)

    # ---------- 工具 ----------
    def pick_step(self):
        p, _ = QFileDialog.getOpenFileName(self, '选择 STEP', '', 'STEP (*.stp *.step);;All (*.*)')
        if p:
            self.ed_step.setText(p)

    def logmsg(self, s):
        self.log.append(str(s))
        sb = self.log.verticalScrollBar()
        sb.setValue(sb.maximum())

    def set_pick_mode(self, mode, checked):
        if checked:
            self.pick_mode = mode
            self.viewer.set_weld_mode(mode == 'weld')
            name = {'fix': '固定面', 'load': '加载面', 'weld': '焊缝豁免线/点'}[mode]
            self.logmsg('单击指派模式：%s' % name)

    def on_bg_changed(self, idx):
        key = self.cmb_bg.itemData(idx)
        if key:
            self.viewer.set_background(key)
            label = self.viewer.BG_MODE.get(key, (key,))[0]
            self.logmsg('视图背景：%s' % label)

    def on_shade_changed(self, checked):
        self.viewer.shade = bool(checked)
        self.viewer.redraw()
        self.logmsg('实体着色：%s' % ('开' if checked else '关'))

    def on_material_selected(self, name):
        """选常用材质后，自动填入 E/ν/ρ/许用应力，并给出口径提示。"""
        if not hasattr(self, 'ed') or 'E' not in self.ed:
            return
        vals = materials.get(name)
        if vals is None:
            self.lbl_mat_hint.setText('手动填写 E/ν/ρ/许用应力。')
            return
        E, nu, rho, allow, note = vals
        self.ed['E'].setText('%.0f' % E)
        self.ed['NU'].setText('%g' % nu)
        self.ed['rho'].setText('%.0f' % rho)
        self.ed['allow_stress'].setText('%g' % allow)
        self.lbl_mat_hint.setText('E %.0f · ν %g · ρ %.0f · 参考许用 %g MPa。%s' %
                                  (E, nu, rho, allow, note))
        if hasattr(self, 'log'):
            self.logmsg('材质预设：%s → E=%.0f, ν=%g, ρ=%.0f, 参考许用=%g MPa' %
                        (name, E, nu, rho, allow))

    def pick_color(self, kind):
        cur = self.fix_color if kind == 'fix' else self.load_color
        c = QColorDialog.getColor(QColor(*cur), self, '选择%s颜色' % ('固定面' if kind == 'fix' else '加载面'))
        if not c.isValid():
            return
        rgb = (c.red(), c.green(), c.blue())
        if kind == 'fix':
            self.fix_color = rgb
            self.btn_fix_color.setText('固定色：%d,%d,%d' % rgb)
        else:
            self.load_color = rgb
            self.btn_load_color.setText('加载色：%d,%d,%d' % rgb)
        self.logmsg('%s颜色设为 RGB%s' % ('固定面' if kind == 'fix' else '加载面', rgb))

    def update_mesh_hint(self):
        """按模型尺寸给出网格尺寸建议上限（约最短包围边/12，并给出保守推荐）。"""
        if not self.faces_info or 'bbox' not in self.faces_info:
            self.lbl_mesh_hint.setText('解析几何后给出建议')
            self.lbl_mesh_hint.setStyleSheet('color:#B24A00;')
            return
        bb = self.faces_info['bbox']
        span = np.array(bb['hi']) - np.array(bb['lo'])
        short = min(s for s in span if s > 1e-6)
        # 依据经验：最短边方向至少分 10 段(上限)、14 段(推荐)，避免网格过粗导致误差率飙升
        recommend = max(3.0, short/14.0)
        hard_max = max(6.0, short/10.0)
        self.lbl_mesh_hint.setText('≤%.0f mm（推荐 %.0f）' % (hard_max, recommend))
        self._mesh_recommend = recommend
        self._mesh_max = hard_max
        self.lbl_mesh_hint.setStyleSheet('color:#B24A00;')

    def face_desc(self, tag):
        if not self.faces_info:
            return ''
        for f in self.faces_info['faces']:
            if f['tag'] == tag:
                return '中心(%.0f,%.0f,%.0f) 面积%.0fmm²' % (f['cx'], f['cy'], f['cz'], f['area'])
        return '面ID %d' % tag

    # ---------- 三维点选 ----------
    def on_viewer_hover(self, tag):
        if tag is None:
            self.lbl_hover.setText('悬停：—')
        else:
            kind = '固定面' if tag in self.fix_set else ('加载面' if tag in self.load_set else '未指派')
            self.lbl_hover.setText('悬停：面 %d（%s）· %s' % (tag, kind, self.face_desc(tag)))

    def on_viewer_hover_edge(self, tag, length):
        if tag is None:
            self.lbl_hover.setText('悬停：—')
        else:
            self.lbl_hover.setText('悬停：焊缝候选边 %d · 长度 %.1f mm（单击豁免整条边）' % (tag, length))

    def on_viewer_pick(self, tag, x, y):
        target = self.fix_set if self.pick_mode == 'fix' else self.load_set
        other = self.load_set if self.pick_mode == 'fix' else self.fix_set
        if tag in target:
            target.discard(tag)
            action = '取消指派'
        else:
            target.add(tag); other.discard(tag)
            action = '指派为%s' % ('固定面' if self.pick_mode == 'fix' else '加载面')
        self.refresh_selection()
        desc = self.face_desc(tag)
        msg = '面 %d %s\n%s' % (tag, action, desc)
        self.logmsg('点选：%s' % msg.replace('\n', ' '))
        try:
            QToolTip.showText(self.viewer.mapToGlobal(QPoint(int(x), int(y))), msg, self, msecShowTime=2600)
        except Exception:
            pass

    def _rebuild_weld(self):
        """按历史记录重建豁免点/豁免线，便于统一撤销。"""
        self.weld_zones = []
        self.weld_lines = []
        edge_tags = []
        for item in self.weld_history:
            if item.get('kind') == 'line':
                self.weld_lines.extend(item['lines'])
                edge_tags.append(item['edge_tag'])
            else:
                self.weld_zones.append(item['zone'])
        self.viewer.set_weld_zones(self.weld_zones)
        self.viewer.set_weld_edges(edge_tags)
        self.lbl_weld.setText('豁免：点%d / 线%d' % (len(self.weld_zones), len(edge_tags)))

    def on_weld_pick(self, p3, x, y, edge_info=None):
        """点中边线→整条几何边作为胶囊豁免带；否则回退为球形豁免点。"""
        try:
            r = float(self.ed_weld_r.text())
            if r <= 0:
                raise ValueError
        except ValueError:
            QToolTip.showText(self.viewer.mapToGlobal(QPoint(int(x), int(y))),
                              '豁免半径必须为正数', self, msecShowTime=2000)
            return
        if edge_info is not None and edge_info.get('segments'):
            tag = int(edge_info['tag'])
            # toggle：同一条几何边再次点击 → 取消该处豁免
            hit = next((i for i, it in enumerate(self.weld_history)
                        if it.get('kind') == 'line' and it.get('edge_tag') == tag), None)
            if hit is not None:
                self.weld_history.pop(hit)
                self._rebuild_weld()
                msg = '已取消焊缝边 %d 的豁免（再次点击同一边）' % tag
            else:
                lines = []
                for a, b in edge_info['segments']:
                    lines.append([float(a[0]), float(a[1]), float(a[2]),
                                  float(b[0]), float(b[1]), float(b[2]), r])
                self.weld_history.append(dict(kind='line', lines=lines,
                                              edge_tag=tag,
                                              length=float(edge_info.get('length', 0.0))))
                self._rebuild_weld()
                msg = ('已选焊缝边 %d（全长 %.1f mm）\n'
                       '按半径 %gmm 生成胶囊形豁免带\n该焊缝应力奇异不计入判定\n'
                       '（再次点击此边可取消）'
                       % (tag, edge_info.get('length', 0.0), r))
        else:
            p = np.asarray(p3, dtype=float)
            # toggle：新点落在已有豁免球半径内 → 视为"同一个点"，取消
            hit = None
            for i, it in enumerate(self.weld_history):
                if it.get('kind') != 'point':
                    continue
                z = np.asarray(it['zone'][:3], dtype=float)
                if np.linalg.norm(p - z) <= float(it['zone'][3]):
                    hit = i
                    break
            if hit is not None:
                self.weld_history.pop(hit)
                self._rebuild_weld()
                msg = '已取消该处焊缝豁免球（再次点击同一区域）'
            else:
                zone = [float(p3[0]), float(p3[1]), float(p3[2]), r]
                self.weld_history.append(dict(kind='point', zone=zone))
                self._rebuild_weld()
                msg = ('已加焊缝豁免球\n中心(%.0f,%.0f,%.0f) 半径%gmm\n'
                       '该区应力奇异不计入判定\n（再次点击此区域可取消）' % (p3[0], p3[1], p3[2], r))
        self.logmsg('焊缝豁免：%s' % msg.replace('\n', ' '))
        try:
            QToolTip.showText(self.viewer.mapToGlobal(QPoint(int(x), int(y))), msg, self, msecShowTime=2600)
        except Exception:
            pass

    def undo_weld(self):
        if not self.weld_history:
            return
        item = self.weld_history.pop()
        self._rebuild_weld()
        what = '边线' if item.get('kind') == 'line' else '豁免球'
        self.logmsg('撤销焊缝%s，剩余 %d 条记录' % (what, len(self.weld_history)))

    def clear_weld(self):
        self.weld_history = []
        self._rebuild_weld()
        self.logmsg('已清空全部焊缝豁免区')

    def refresh_selection(self):
        colors = {}
        for t in self.fix_set:
            colors[t] = (0.96, 0.42, 0.36)
        for t in self.load_set:
            colors[t] = (0.42, 0.70, 1.0)
        self.viewer.set_selected_colors(colors)
        self.refresh_face_values()

    def select_by_color(self):
        if not self.faces_info:
            QMessageBox.warning(self, '提示', '请先解析几何'); return
        ft = core.faces_by_color(self.faces_info, self.fix_color, tol=70)
        lt = core.faces_by_color(self.faces_info, self.load_color, tol=70)
        both = set(ft) & set(lt)
        ft = [t for t in ft if t not in both]
        lt = [t for t in lt if t not in both]
        if not ft or not lt:
            QMessageBox.warning(self, '颜色选面失败',
                                '没有同时找到两种颜色的候选面。\n固定色 %s 找到 %d 面；加载色 %s 找到 %d 面。'
                                % (self.fix_color, len(ft), self.load_color, len(lt)))
            return
        self.fix_set = set(ft); self.load_set = set(lt)
        self.refresh_selection()
        self.logmsg('按颜色选面：固定 %s，加载 %s' % (ft, lt))

    def auto_pick_faces(self):
        if not self.faces_info:
            QMessageBox.warning(self, '提示', '请先解析几何'); return
        sf = self.faces_info.get('suggest_fixed')
        sl = self.faces_info.get('suggest_load')
        if not sf or not sl:
            QMessageBox.warning(self, '提示', '未能从几何推荐固定/加载面，请手动选择'); return
        self.fix_set = set(sf); self.load_set = set(sl)
        self.refresh_selection()
        self.logmsg('自动选面：固定面 tag=%s，加载面 tag=%s' %
                    (','.join(map(str, sf)), ','.join(map(str, sl))))

    def on_face_click(self, row, col):
        if not self.faces_info or col not in (0, 1):
            return
        item = self.face_tbl.item(row, 2)
        if not item:
            return
        tag = int(item.text())
        if col == 0:
            self.toggle(self.fix_set, self.load_set, tag)
        else:
            self.toggle(self.load_set, self.fix_set, tag)
        self.refresh_selection()

    def toggle(self, s, other, tag):
        if tag in s:
            s.discard(tag)
        else:
            s.add(tag); other.discard(tag)

    def clear_faces(self):
        self.fix_set.clear(); self.load_set.clear()
        self.refresh_selection()

    def refresh_face_values(self):
        for r in range(self.face_tbl.rowCount()):
            tag = int(self.face_tbl.item(r, 2).text())
            self.face_tbl.setItem(r, 0, QTableWidgetItem('✔' if tag in self.fix_set else ''))
            self.face_tbl.setItem(r, 1, QTableWidgetItem('✔' if tag in self.load_set else ''))

    def parse_step(self):
        p = self.ed_step.text().strip()
        if not p or not os.path.exists(p):
            QMessageBox.critical(self, '错误', '请先选择有效的 STEP 文件'); return
        self.logmsg('解析几何：%s' % p)
        try:
            info = core.probe_step(p, min_area=1000.0, fuse=True)
        except Exception as e:
            self.logmsg('解析失败：%s' % e); QMessageBox.critical(self, '解析失败', str(e)); return
        self.faces_info = info
        self.fix_set.clear(); self.load_set.clear()
        self.weld_history = []; self._rebuild_weld()
        self.logmsg('实体 %d 个，候选面 %d 个' % (info['solids'], len(info['faces'])))
        self.logmsg('几何推荐：固定面 tag=%s，加载面 tag=%s' %
                    (','.join(map(str, info.get('suggest_fixed', []))),
                     ','.join(map(str, info.get('suggest_load', [])))))
        self.face_tbl.setRowCount(0)
        for f in info['faces'][:40]:
            r = self.face_tbl.rowCount(); self.face_tbl.insertRow(r)
            vals = ['', '', str(f['tag']), '%.0f' % f['area'],
                    '(%.0f,%.0f,%.0f)' % (f['cx'], f['cy'], f['cz']), f['normal_axis']]
            for c, v in enumerate(vals):
                self.face_tbl.setItem(r, c, QTableWidgetItem(v))
        self.update_mesh_hint()
        if 'preview' in info:
            self.viewer.set_model(info['preview'])
            self.refresh_selection()
        QMessageBox.information(self, '完成',
                                '解析出 %d 个候选面。\n'
                                '右侧三维预览：按住中键移动=平移；按住中键点一下右键松开后移动=缩放(上放大下缩小)；按住中键+右键不放移动=旋转；左键单击面指派。滚轮也可缩放。'
                                % len(info['faces']))

    def collect_cfg(self):
        p = self.ed_step.text().strip()
        if not p or not os.path.exists(p):
            raise ValueError('请选择 STEP 文件')
        if not self.fix_set:
            raise ValueError('请至少指派一个固定面')
        if not self.load_set:
            raise ValueError('请至少指派一个加载面')
        dirs = [(k, self.DIRS[k]) for k, cb in self.dir_cb.items() if cb.isChecked()]
        if not dirs:
            raise ValueError('请至少选择一个载荷方向')
        gl = [float(x) for x in self.ed_g.text().replace('，', ',').split(',') if x.strip()]
        if not gl:
            raise ValueError('请填写 g 倍率')
        fx = self.ed_fx.text().strip()
        try:
            standoff = float(fx) if fx else 15.0
        except ValueError:
            raise ValueError('奇异区排除距离必须是数字')
        try:
            mesh_size = float(self.ed['mesh_size'].text())
        except ValueError:
            raise ValueError('网格尺寸必须是数字')
        # 网格尺寸约束：过小会拖慢求解甚至内存不足，过大误差率高
        if mesh_size < 2.0:
            raise ValueError('网格尺寸不能小于 2mm（过细会导致求解极慢/内存不足）')
        if mesh_size > 50.0:
            raise ValueError('网格尺寸不能大于 50mm（过粗误差率会远超 20%）')
        if hasattr(self, '_mesh_max') and mesh_size > self._mesh_max:
            raise ValueError('网格尺寸 %gmm 超过模型建议上限 %gmm，误差率会超标；请细化网格。'
                             % (mesh_size, self._mesh_max))
        try:
            err_limit = float(self.ed['error_limit'].text())
        except ValueError:
            raise ValueError('误差上限必须是数字')
        if err_limit <= 0:
            raise ValueError('误差上限必须大于 0')
        return dict(
            step_path=p, out_dir=DEFAULT_OUT,
            mesh_size=mesh_size,
            fixed_tags=sorted(self.fix_set), load_tags=sorted(self.load_set),
            E=float(self.ed['E'].text()), NU=float(self.ed['NU'].text()),
            rho=float(self.ed['rho'].text())*1e-9,
            mass_arm=float(self.ed['mass_arm'].text()),
            mass_load=float(self.ed['mass_load'].text()),
            allow_stress=float(self.ed['allow_stress'].text()),
            allow_disp=float(self.ed['allow_disp'].text()),
            error_limit=err_limit,
            weld_zones=[list(z) for z in self.weld_zones],
            weld_lines=[list(x) for x in self.weld_lines],
            directions=dirs, g_levels=gl,
            fixed_x=None, standoff=standoff, fuse=True)

    def run(self):
        if self.running:
            return
        try:
            cfg = self.collect_cfg()
        except Exception as e:
            QMessageBox.critical(self, '参数错误', str(e)); return
        self.cfg = cfg
        self.running = True
        self.btn_run.setEnabled(False)
        self.progress.show(); self.lbl_status.setText('分析中…')
        def worker():
            def prog(s): self.signals.progress.emit(s)
            try:
                results, meta, mesh = core.run_analysis(cfg, progress=prog)
                self.signals.done.emit(results, meta, mesh)
            except Exception as e:
                self.signals.failed.emit(traceback.format_exc())
        threading.Thread(target=worker, daemon=True).start()

    def on_progress(self, s):
        self.logmsg(s)
        self.lbl_status.setText(s[-40:])

    def on_done(self, results, meta, mesh):
        self.running = False
        self.btn_run.setEnabled(True); self.progress.hide(); self.lbl_status.setText('完成')
        self.results, self.meta, self.mesh = results, meta, mesh
        err_limit = meta.get('error_limit', 20.0)
        self.res_tbl.setRowCount(0)
        for r in results:
            row = self.res_tbl.rowCount(); self.res_tbl.insertRow(row)
            er = r.get('error_rate')
            er_txt = ('%.2f%% %s' % (er, '✔' if er <= err_limit else '✘')) if er is not None else '—'
            vals = [r['name'], str(r['g']), '%.2f' % r['peak'], '%.2f' % r['eng'],
                    '%.4f' % r['umax'], '%.2f' % r['sf_eng'], er_txt,
                    '合格' if (r['ok_stress'] and r['ok_disp']) else '超限']
            for c, v in enumerate(vals):
                self.res_tbl.setItem(row, c, QTableWidgetItem(v))
        self.logmsg('=== 完成：%d 个工况 ===' % len(results))
        max_err = meta.get('max_error', 0.0)
        grid_ok = meta.get('grid_ok', True)
        self.logmsg('网格误差率：最大 %.2f%%（上限 %g%%）→ %s' %
                    (max_err, err_limit, '合格' if grid_ok else '偏大，建议细化网格'))
        if grid_ok:
            msg = '分析完成，共 %d 个工况。\n网格误差率 %.2f%% ≤ %g%%，网格精度合格。\n点"生成报告"输出。' % (
                len(results), max_err, err_limit)
            QMessageBox.information(self, '完成', msg)
        else:
            msg = ('分析完成，共 %d 个工况。\n\n⚠ 网格误差率 %.2f%% 超过上限 %g%%，'
                   '网格偏粗、数值精度受影响。\n建议细化网格（尺寸按约 0.7 倍递减）后重新分析，'
                   '直到误差率降到上限内且应力/位移趋于稳定。\n\n点"生成报告"输出。'
                   % (len(results), max_err, err_limit))
            QMessageBox.warning(self, '网格误差偏大', msg)

    def on_failed(self, err):
        self.running = False
        self.btn_run.setEnabled(True); self.progress.hide(); self.lbl_status.setText('失败')
        self.logmsg(err)
        QMessageBox.critical(self, '分析失败', err[-600:])

    # ---------- CATIA 原生 CAE 对标 ----------
    def run_catia_compare(self):
        if catia_cae is None:
            QMessageBox.critical(self, 'CATIA 不可用', '未加载 catia_cae 模块（可能缺 pywin32 或非 Windows）'); return
        if self.running:
            QMessageBox.information(self, '请稍候', '上一个分析还在运行'); return
        # 用当前界面参数作为对标口径；若尚未配置则用 collect_cfg（同样要求选面/方向）
        try:
            cfg = self.collect_cfg()
        except Exception as e:
            QMessageBox.critical(self, '参数错误', str(e)); return
        self.btn_catia.setEnabled(False)
        self.progress.show(); self.lbl_status.setText('CATIA 对标中…')
        self.logmsg('=== 启动 CATIA 原生对标（参数与自研一致：%g/%g kg）==='
                    % (cfg['mass_arm'], cfg['mass_load']))

        def worker():
            def prog(s): self.signals.progress.emit(s)
            try:
                # 阶段1：从已发布面的 CATPart 自动搭分析文档 + 挂约束/载荷/体力
                # + 设第一组力 + 算第一遍。幂等：文档已就绪则直接复用。
                prog('  阶段1/2：自动准备分析文档（建文档/挂约束载荷体力/算第一遍）…')
                info = catia_cae.prepare_doc(cfg, progress=prog)
                doc = info['doc_name']
                prog('  分析文档就绪：%s（零件 %s）' % (doc, info['part_name']))

                # 阶段2：检查云图。CATIA 本机无法自动建带数据的云图，须用户 GUI 点一次。
                ok, msgs = catia_cae.cloud_ready(doc, progress=prog)
                if not ok:
                    # 弹提示让用户切到 CATIA 点云图；后台线程在此等待用户确认。
                    self._catia_cloud_event.clear()
                    tip = ('分析文档已自动搭好并算完第一遍。\n\n'
                           '请切到 CATIA，在 Static Case Solution 下点出这两个云图：\n'
                           '  1) Von Mises stress (nodal values)\n'
                           '  2) Translational displacement vector\n\n'
                           '点完后回到本窗口，按下面的按钮继续（只需点这一次，'
                           '之后 12 工况全自动）。')
                    self.signals.catia_need_cloud.emit(doc, tip)
                    self._catia_cloud_event.wait()   # 等用户在提示框按"确定继续"
                    ok, msgs = catia_cae.cloud_ready(doc, progress=prog)
                    if not ok:
                        raise RuntimeError('云图仍未就绪：' + '\n'.join(msgs))

                # 阶段3：跑 12 工况 + 读数 + 出表（云图数据会随工况自动更新）
                prog('  阶段2/2：云图就绪，自动跑全部工况…')
                cmp_rows, jp, cp = catia_cae.run(cfg, doc_name=doc, progress=prog)
                self.signals.catia_done.emit(cmp_rows, jp, cp)
            except Exception as e:
                # 必须发专用信号：若误发 failed，on_failed 不恢复 btn_catia，
                # 按钮会永久变灰，用户只能重启程序。
                self.signals.catia_failed.emit('CATIA 对标失败：\n' + traceback.format_exc())

        threading.Thread(target=worker, daemon=True).start()

    def on_catia_need_cloud(self, doc, tip):
        # 主线程弹窗：用户切到 CATIA 点云图后回来按 OK，唤醒后台线程继续。
        self.lbl_status.setText('等待点云图…')
        self.logmsg('请在 CATIA 点出 Von Mises 与位移云图，点完后按确定继续')
        QMessageBox.information(self, '请在 CATIA 点云图（只需一次）', tip)
        self._catia_cloud_event.set()

    def on_catia_failed(self, err):
        # 无论成功失败都要恢复按钮，否则一次失败就永久禁用。
        self.btn_catia.setEnabled(True)
        self.progress.hide()
        self.lbl_status.setText('对标失败')
        self.logmsg(err)
        QMessageBox.critical(self, 'CATIA 对标失败', err[-800:])

    def on_catia_done(self, cmp_rows, jp, cp):
        self.btn_catia.setEnabled(True); self.progress.hide(); self.lbl_status.setText('CATIA 对标完成')
        self.res_tbl.setRowCount(0)
        self.res_tbl.setHorizontalHeaderLabels(
            ['工况', 'g', 'CATIA应力', '自研应力', '应力比', 'CATIA位移', '自研位移', '位移比'])
        for r in cmp_rows:
            row = self.res_tbl.rowCount(); self.res_tbl.insertRow(row)
            f = lambda v, p=2: ('%.*f' % (p, v)) if isinstance(v, (int, float)) else '—'
            vals = [r['name'], str(r['g']), f(r.get('mises')), f(r.get('self_vm')),
                    f(r.get('vm_ratio')), f(r.get('disp'), 4), f(r.get('self_u'), 4),
                    f(r.get('u_ratio'))]
            for c, v in enumerate(vals):
                self.res_tbl.setItem(row, c, QTableWidgetItem(v))
        vr = [r['vm_ratio'] for r in cmp_rows if r.get('vm_ratio')]
        ur = [r['u_ratio'] for r in cmp_rows if r.get('u_ratio')]
        summary = 'CATIA 对标完成，共 %d 工况。' % len(cmp_rows)
        if vr:
            summary += '\n应力比(CATIA/自研)：中位 %.3f' % np.median(vr)
        if ur:
            summary += '\n位移比：中位 %.3f' % np.median(ur)
        summary += '\n对标表：%s' % jp
        self.logmsg(summary)
        QMessageBox.information(self, 'CATIA 对标完成', summary)

    def make_report(self):
        if not self.results:
            QMessageBox.warning(self, '提示', '请先运行分析'); return
        try:
            self.logmsg('生成报告…')
            path, imgs = report_gen.build_report(self.cfg, self.results, self.meta,
                                                 self.cfg['out_dir'], title='应力分析报告')
            self.logmsg('报告：%s' % path)
            pdf = os.path.join(self.cfg['out_dir'], 'report.pdf')
            if os.path.exists(EDGE):
                try:
                    subprocess.run([EDGE, '--headless=new', '--disable-gpu',
                                    '--no-pdf-header-footer', '--print-to-pdf='+pdf,
                                    'file:///'+path.replace('\\', '/')],
                                   timeout=120, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    if os.path.exists(pdf):
                        self.logmsg('PDF：%s' % pdf)
                except Exception as e:
                    self.logmsg('PDF失败：%s' % e)
            QMessageBox.information(self, '完成', '报告已生成在：\n%s' % self.cfg['out_dir'])
        except Exception as e:
            QMessageBox.critical(self, '报告失败', traceback.format_exc()[-800:])

    def make_catia_report(self):
        """⑥ 由 CATIA 对标结果生成独立报告（含应力/变形云图）。"""
        out_dir = self.cfg['out_dir'] if self.cfg else DEFAULT_OUT
        cmp_path = os.path.join(out_dir, 'catia_compare.json')
        if not os.path.exists(cmp_path):
            QMessageBox.warning(self, '提示',
                                '还没有 CATIA 对标结果，请先点"⑤ CATIA 对标"跑一遍。\n'
                                '报告需要 results/catia_compare.json。')
            return
        try:
            self.logmsg('生成 CATIA 报告…')
            # 优先用已分析的 cfg；否则从界面参数拼一个轻量 cfg（不要求选面）
            if self.cfg:
                cfg = dict(self.cfg)
            else:
                def ev(key, default):
                    try:
                        return float(self.ed[key].text())
                    except Exception:
                        return default
                cfg = dict(step_path=self.ed_step.text().strip() or '—',
                           out_dir=out_dir,
                           E=ev('E', 200000.0), NU=ev('NU', 0.3),
                           rho=ev('rho', 7850.0) * 1e-9,
                           mass_arm=ev('mass_arm', 27.0),
                           mass_load=ev('mass_load', 200.0),
                           allow_stress=ev('allow_stress', 50.0),
                           allow_disp=ev('allow_disp', 0.2))
            path, imgs = report_gen.build_catia_report(cfg, out_dir)
            self.logmsg('CATIA 报告：%s' % path)
            pdf = os.path.join(out_dir, 'catia_report.pdf')
            if os.path.exists(EDGE):
                # 旧 PDF 若被预览器占用会导致写入失败：先删，占用则改用带时间戳的名字。
                if os.path.exists(pdf):
                    try:
                        os.remove(pdf)
                    except Exception:
                        import time as _t
                        pdf = os.path.join(out_dir, 'catia_report_%s.pdf' % _t.strftime('%H%M%S'))
                try:
                    subprocess.run([EDGE, '--headless=new', '--disable-gpu',
                                    '--no-pdf-header-footer', '--print-to-pdf='+pdf,
                                    'file:///'+path.replace('\\', '/')],
                                   timeout=120, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    if os.path.exists(pdf):
                        self.logmsg('CATIA 报告 PDF：%s' % pdf)
                    else:
                        self.logmsg('CATIA 报告 PDF 生成失败（PDF 可能被占用），HTML 报告已正常生成')
                except Exception as e:
                    self.logmsg('CATIA 报告 PDF 失败：%s' % e)
            QMessageBox.information(self, '完成', 'CATIA 报告已生成在：\n%s\n\n'
                                    '含 %d 张云图（有节点场的工况，含最大应力位置定位图）。' % (out_dir, len(imgs)))
        except Exception as e:
            QMessageBox.critical(self, 'CATIA 报告失败', traceback.format_exc()[-800:])

    def save_catia_archive(self):
        """点云图后把当前 CATIA 分析文档存成档案（首次会弹一次确认框，之后秒存）。"""
        if catia_cae is None:
            QMessageBox.critical(self, 'CATIA 不可用', '未加载 catia_cae 模块'); return
        def worker():
            try:
                full = catia_cae.save_archive(CATIA_ARCHIVE)
                self.signals.progress.emit('CATIA 档案已保存：%s' % full)
            except Exception:
                self.signals.catia_failed.emit('存档失败：\n' + traceback.format_exc())
        threading.Thread(target=worker, daemon=True).start()

    def open_catia_archive(self):
        """打开已存档案，之后跑对标/截图直接复用，无需重建。"""
        if catia_cae is None:
            QMessageBox.critical(self, 'CATIA 不可用', '未加载 catia_cae 模块'); return
        if not os.path.exists(CATIA_ARCHIVE):
            QMessageBox.information(self, '无档案', '还没有存档。请先在 CATIA 点云图后点“存档(CATIA)”。'); return
        def worker():
            try:
                name = catia_cae.open_archive(CATIA_ARCHIVE,
                                              progress=lambda s: self.signals.progress.emit(s))
                self.signals.progress.emit('已打开 CATIA 档案：%s（可直接跑对标/截图）' % name)
            except Exception:
                self.signals.catia_failed.emit('打开档案失败：\n' + traceback.format_exc())
        threading.Thread(target=worker, daemon=True).start()

    def open_outdir(self):
        d = self.cfg['out_dir'] if self.cfg else DEFAULT_OUT
        if os.path.exists(d):
            os.startfile(d)
        else:
            QMessageBox.information(self, '提示', '目录不存在：%s' % d)


def main():
    app = QApplication(sys.argv)
    w = App()
    w.show()
    sys.exit(app.exec())


if __name__ == '__main__':
    main()
