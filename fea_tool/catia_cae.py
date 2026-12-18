# -*- coding: utf-8 -*-
"""CATIA V5 (B32) 原生 CAE 对标模块。

作用
----
用 CATIA GPS 原生静力分析，按与自研工具【完全相同的参数口径】跑六个方向 × g 档，
读出 von Mises 峰值 / 合位移峰值 / Global Error Rate，生成与自研结果的对标表。

前置条件（须在 CATIA GUI 手工完成一次；本模块不自动做这些）
----------------------------------------------------------
1. 零件已合并为单实体、已附材料（如 Steel）；
2. 已发布固定面(pub 第1个) 与 加载面(pub 第2个)；
3. 已建 Analysis 文档并导入零件，Restraints 下有 Clamp←固定面，
   Loads 下有 Distributed Force←加载面；
4. Loads 下已建 Force Density（体力）并用 AddSupportFromPart(prod, part) 挂整零件；
5. Static Case Solution 下已点出 von Mises stress / Translational displacement 两个云图。

本模块只复用当前这台 CATIA 里已就绪的分析文档，运行工况 + 读数 + 对标。
所有载荷参数来自自研 cfg（mass_arm / mass_load / directions / g_levels），
避免两边口径不一致。

独立运行：
    python catia_cae.py [自研cfg.json]
不带参数时用与当前工程一致的默认口径（27kg/200kg，6方向，g=2,3）。
"""
import os
import sys
import csv
import json
import time
import pythoncom
import win32com.client as wc
from win32com.client import gencache

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_ANALYSIS_DOC = "Analysis1.CATAnalysis"
G_ACC = 9810.0          # mm/s^2 = 1g（与自研 core.py 一致）
IMG_DIR = r"E:\catia_poc\imgdata"

DIRS_DEFAULT = [
    ("A_downZ", [0, 0, -1]), ("B_sideY", [0, -1, 0]), ("C_axialX", [-1, 0, 0]),
    ("P_X", [1, 0, 0]), ("P_Y", [0, 1, 0]), ("P_Z", [0, 0, 1]),
]


# ---------------- COM 读值辅助 ----------------
def _dispatch(x):
    return wc.dynamic.Dispatch(x)


def find_force_params(an):
    """定位外载面力与自重载荷(体力)的力矢量三分量参数。"""
    fp, fdp = {}, {}
    ps = _dispatch(an.Parameters)
    for i in range(1, ps.Count + 1):
        p = _dispatch(ps.Item(i))
        nm = p.Name
        if "Force Vector" not in nm:
            continue
        for suf, ax in (("力.1", 0), ("力.2", 1), ("力.3", 2)):
            if not nm.endswith(suf):
                continue
            if "Force Density" in nm:
                fdp[ax] = p
            elif "Distributed Force" in nm:
                fp[ax] = p
    return fp, fdp


def read_error(an):
    ps = _dispatch(an.Parameters)
    for i in range(1, ps.Count + 1):
        p = _dispatch(ps.Item(i))
        nm = p.Name
        if "Global Error Rate" in nm and "Error Rate (%)\\" in nm:
            try:
                return p.Value
            except Exception:
                return None
    return None


def get_images(case):
    """每次 Compute 后重新取云图引用（Compute 会使旧引用失效）。"""
    sets = _dispatch(case.AnalysisSets)
    sol = None
    for i in range(1, sets.Count + 1):
        s = _dispatch(sets.Item(i, 3))
        if "Solution" in s.Name:
            sol = gencache.EnsureDispatch(s)
            break
    if sol is None:
        raise RuntimeError("找不到 Static Case Solution 集合")
    imgs = gencache.EnsureDispatch(sol.AnalysisImages)
    out = {}
    for j in range(1, imgs.Count + 1):
        im = gencache.EnsureDispatch(imgs.Item(j))
        if "Von Mises" in im.Name:
            out["vonmises"] = im
        elif "displacement" in im.Name:
            out["disp"] = im
    if "vonmises" not in out or "disp" not in out:
        raise RuntimeError("云图未就绪：需要在 GUI 点出 von Mises 与 displacement 两个云图")
    return out


def parse_vals(path, ncol):
    rows = []
    with open(path, encoding="utf-8", errors="ignore") as f:
        for i, line in enumerate(f):
            if i < 3:
                continue
            parts = [x for x in line.rstrip("\n\r").split("\t") if x.strip() != ""]
            if len(parts) < ncol:
                continue
            try:
                rows.append([float(x) for x in parts[-ncol:]])
            except ValueError:
                pass
    return __import__("numpy").array(rows)


import numpy as np  # noqa: E402


def _read_max(case, folder, tag=None, save_dir=None):
    """Compute 后导出两个云图并取精确峰值。

    tag/save_dir 给定时，把本工况的节点场另存为带标签的文件，
    供 CATIA 报告逐工况画云图用（否则每次导出会被下一工况覆盖）。
    """
    import os as _os
    import shutil as _sh
    imgs = get_images(case)
    imgs["vonmises"].ExportData(folder, "vonmises", "txt")
    imgs["disp"].ExportData(folder, "disp", "txt")
    vm_txt = _os.path.join(IMG_DIR, "vonmises.txt")
    disp_txt = _os.path.join(IMG_DIR, "disp.txt")
    vm = float(parse_vals(vm_txt, 1).max())
    d = parse_vals(disp_txt, 3)
    disp = float(np.sqrt((d ** 2).sum(axis=1)).max())
    if tag and save_dir:
        try:
            _os.makedirs(save_dir, exist_ok=True)
            _sh.copyfile(vm_txt, _os.path.join(save_dir, "catia_vm_%s.txt" % tag))
            _sh.copyfile(disp_txt, _os.path.join(save_dir, "catia_disp_%s.txt" % tag))
        except Exception as e:
            emit_safe = globals().get("print")
            if emit_safe:
                emit_safe("  [warn] 节点场另存失败: %s" % e)
    return vm, disp


# ---------------- 自动搭分析文档（选2：面发布后一键） ----------------
def cloud_ready(doc_name=None, progress=None):
    """只读检查两个云图是否已点出且带数据（能导出）。返回 (ok, msgs)。"""
    msgs = []
    try:
        pythoncom.CoInitialize()
        app = wc.dynamic.Dispatch(wc.GetActiveObject("CATIA.Application"))
        D = wc.dynamic.Dispatch(app.Documents)
        an_doc = None
        if doc_name:
            try:
                an_doc = wc.dynamic.Dispatch(D.Item(doc_name))
            except Exception:
                pass
        if an_doc is None:
            for i in range(1, D.Count + 1):
                d = wc.dynamic.Dispatch(D.Item(i))
                try:
                    if d.Name.lower().endswith(".catanalysis"):
                        an_doc = d
                        break
                except Exception:
                    pass
        if an_doc is None:
            return False, ["✗ 找不到分析文档"]
        an = wc.dynamic.Dispatch(an_doc.Analysis)
        model = wc.dynamic.Dispatch(wc.dynamic.Dispatch(an.AnalysisModels).Item(1))
        case = wc.dynamic.Dispatch(wc.dynamic.Dispatch(model.AnalysisCases).Item(1))
        imgs = get_images(case)   # 缺云图会抛异常
        msgs.append("✓ 已点出应力/位移云图(2)")
        return True, msgs
    except Exception as e:
        msgs.append("✗ 云图未就绪：%s" % str(e)[:100])
        if progress:
            progress("  " + msgs[-1])
        return False, msgs


def prepare_doc(cfg=None, progress=None, first_case=None):
    """从已发布面的 CATPart 自动搭好分析文档并算第一遍。幂等：已就绪则复用。

    做：连接 CATIA → 找/建 Analysis 文档 → 导入已发布面的零件 →
    Clamp(固定面 pub1) + Distributed Force(加载面 pub2) +
    Force Density 体力挂整零件 → 设第一组力 → Compute 第一遍。
    做完云图需用户在 GUI 点一次（本机 CATIA 无法自动建带数据的云图）。

    返回 dict(doc_name, part_name, status, msgs)。
    """
    def emit(s):
        if progress:
            progress(s)

    cfg = cfg or default_cfg()
    pythoncom.CoInitialize()
    app = wc.dynamic.Dispatch(wc.GetActiveObject("CATIA.Application"))
    Docs = wc.dynamic.Dispatch(app.Documents)
    msgs = []

    def log(tag, ok, msg=""):
        line = "[%s] %s %s" % ("OK" if ok else "FAIL", tag, msg)
        msgs.append(line)
        emit("  " + line)
        return ok

    # 1. 找已发布面的 CATPart
    part_doc = None
    for i in range(1, Docs.Count + 1):
        d = wc.dynamic.Dispatch(Docs.Item(i))
        try:
            nm = d.Name
        except Exception:
            continue
        if not nm.lower().endswith(".catpart"):
            continue
        try:
            pubs = wc.dynamic.Dispatch(wc.dynamic.Dispatch(d.Product).Publications)
            if pubs.Count >= 2:
                part_doc = d
                break
        except Exception:
            pass
    if part_doc is None:
        raise RuntimeError("找不到已发布 ≥2 个面的 CATPart；请先在 CATIA 打开零件并发布固定面/加载面")
    log("发布面零件", True, part_doc.Name)

    prod = wc.dynamic.Dispatch(part_doc.Product)
    part_obj = wc.dynamic.Dispatch(part_doc.Part)
    pubs = wc.dynamic.Dispatch(prod.Publications)
    pub1 = wc.dynamic.Dispatch(pubs.Item(1))   # 固定面
    pub2 = wc.dynamic.Dispatch(pubs.Item(2))   # 加载面

    # 2. 找/建分析文档（优先环境变量指定，其次任意已打开的分析文档，再新建）
    want = os.environ.get("CATIA_ANALYSIS_DOC", DEFAULT_ANALYSIS_DOC)
    an_doc = None
    for i in range(1, Docs.Count + 1):
        d = wc.dynamic.Dispatch(Docs.Item(i))
        try:
            nm = d.Name
        except Exception:
            continue
        if nm.lower().endswith(".catanalysis"):
            an_doc = d
            break
    if an_doc is None:
        an_doc = wc.dynamic.Dispatch(Docs.Add("Analysis"))
        log("建分析文档", True, an_doc.Name)
    else:
        log("复用分析文档", True, an_doc.Name)

    if app.GetWorkbenchId() != "GPSCfg":
        app.StartWorkbench("GPSCfg")
    an = wc.dynamic.Dispatch(an_doc.Analysis)

    # 3. 导入零件（幂等：已有 AnalysisModel 则跳过）
    models = wc.dynamic.Dispatch(an.AnalysisModels)
    if models.Count < 1:
        try:
            an.Import(part_doc)
        except Exception:
            pass
    models = wc.dynamic.Dispatch(an.AnalysisModels)
    if not log("导入零件", models.Count >= 1, "models=%d" % models.Count):
        raise RuntimeError("零件导入分析文档失败")
    model = wc.dynamic.Dispatch(models.Item(1))
    case = wc.dynamic.Dispatch(wc.dynamic.Dispatch(model.AnalysisCases).Item(1))

    # 4. 定位约束集/载荷集
    sets = wc.dynamic.Dispatch(case.AnalysisSets)
    rest = load = None
    for i in range(1, sets.Count + 1):
        s = wc.dynamic.Dispatch(sets.Item(i, 3))
        if "Restraint" in s.Name:
            rest = s
        if "Load" in s.Name:
            load = s
    if rest is None or load is None:
        raise RuntimeError("分析文档缺少约束集/载荷集，无法自动挂接")
    log("定位约束/载荷集", True, "%s / %s" % (rest.Name, load.Name))

    # 5. Clamp 挂固定面
    ents = wc.dynamic.Dispatch(rest.AnalysisEntities)
    if not any("Clamp" in wc.dynamic.Dispatch(ents.Item(i)).Name for i in range(1, ents.Count + 1)):
        wc.dynamic.Dispatch(ents.Add("SAMClamp")).AddSupportFromPublication(prod, pub1)
    log("固定约束Clamp", True)

    # 6. Distributed Force 挂加载面
    ents = wc.dynamic.Dispatch(load.AnalysisEntities)
    if not any("Distributed Force" in wc.dynamic.Dispatch(ents.Item(i)).Name for i in range(1, ents.Count + 1)):
        wc.dynamic.Dispatch(ents.Add("SAMDistributedForce")).AddSupportFromPublication(prod, pub2)
    log("外载DistributedForce", True)

    # 7. Force Density 体力挂整零件（关键：双参数 prod, Part对象）
    fd = None
    ents = wc.dynamic.Dispatch(load.AnalysisEntities)
    fdname = next((wc.dynamic.Dispatch(ents.Item(i)).Name for i in range(1, ents.Count + 1)
                   if "Force Density" in wc.dynamic.Dispatch(ents.Item(i)).Name), None)
    if fdname:
        fd = wc.dynamic.Dispatch(ents.Item(next(i for i in range(1, ents.Count + 1)
                                                if wc.dynamic.Dispatch(ents.Item(i)).Name == fdname)))
    else:
        fd = wc.dynamic.Dispatch(ents.Add("SAMForceDensity"))
    if not wc.dynamic.Dispatch(fd.AnalysisSupports).Count:
        for meth, args in (("AddSupportFromPart", (prod, part_obj)),
                           ("AddSupportFromPart", (part_obj, prod))):
            try:
                getattr(fd, meth)(*args)
                if wc.dynamic.Dispatch(fd.AnalysisSupports).Count:
                    break
            except Exception:
                pass
    log("体力ForceDensity挂整零件", wc.dynamic.Dispatch(fd.AnalysisSupports).Count > 0,
        "supports=%d" % wc.dynamic.Dispatch(fd.AnalysisSupports).Count)

    # 8. 力参数
    fp, fdp = find_force_params(an)
    if not log("力矢量参数", len(fp) == 3 and len(fdp) == 3,
               "外载%d/3 体力%d/3" % (len(fp), len(fdp))):
        raise RuntimeError("力矢量参数不齐，无法设力")

    # 9. 设第一组力并 Compute 第一遍（让 Solution 生成，用户才有云图可点）
    directions = cfg.get("directions") or DIRS_DEFAULT
    g_levels = cfg.get("g_levels") or [2, 3]
    key, vec = (first_case if first_case is not None else (directions[0][0], directions[0][1]))
    dx, dy, dz = float(vec[0]), float(vec[1]), float(vec[2])
    g = float(g_levels[0])
    Fload = float(cfg.get("mass_load", 200.0)) * g * G_ACC / 1000.0
    Fself = float(cfg.get("mass_arm", 27.0)) * g * G_ACC / 1000.0
    for ax, d in ((0, dx), (1, dy), (2, dz)):
        fp[ax].Value = d * Fload
        fdp[ax].Value = d * Fself
    emit("  设第一组力 %s g%g，计算第一遍（约 10 秒）…" % (key, g))
    t = time.time()
    case.Compute()
    log("第一遍Compute", True, "%.1fs" % (time.time() - t))

    return dict(doc_name=an_doc.Name, part_name=part_doc.Name,
                status="prepared", first_case=(key, vec), msgs=msgs)


# ---------------- 主流程 ----------------
def run_catia(cfg, doc_name=None, progress=None):
    """按 cfg 参数在已就绪的 CATIA 分析文档上跑全部工况。

    cfg 需含 mass_arm(kg) / mass_load(kg) / directions[(key,[dx,dy,dz])] / g_levels。
    返回 rows: list of dict(name,g,Fload,Fself,mises,disp,err,sec)。
    """
    def emit(s):
        if progress:
            progress(s)

    pythoncom.CoInitialize()
    app = wc.dynamic.Dispatch(wc.GetActiveObject("CATIA.Application"))
    D = wc.dynamic.Dispatch(app.Documents)
    an_doc = None
    if doc_name:
        try:
            an_doc = wc.dynamic.Dispatch(D.Item(doc_name))
        except Exception:
            pass
    if an_doc is None:
        # 自适应：找任意已打开的分析文档，不再写死 Analysis1.CATAnalysis
        for i in range(1, D.Count + 1):
            d = wc.dynamic.Dispatch(D.Item(i))
            try:
                nm = d.Name
            except Exception:
                continue
            if nm.lower().endswith(".catanalysis"):
                an_doc = d
                break
    if an_doc is None:
        raise RuntimeError("找不到分析文档；请先点按钮自动搭建，或在 CATIA 打开分析文档")
    an = gencache.EnsureDispatch(an_doc.Analysis)
    model = gencache.EnsureDispatch(an.AnalysisModels.Item(1))
    case = gencache.EnsureDispatch(model.AnalysisCases.Item(1))

    fp, fdp = find_force_params(an)
    if len(fp) != 3 or len(fdp) != 3:
        raise RuntimeError("力矢量参数不齐：外载%d/体力%d 分量；请确认已建 Distributed Force 与 Force Density"
                           % (len(fp), len(fdp)))

    os.makedirs(IMG_DIR, exist_ok=True)
    fs = gencache.EnsureDispatch(app.FileSystem)
    folder = gencache.EnsureDispatch(fs.GetFolder(IMG_DIR))
    # 逐工况节点场另存目录（供 CATIA 报告画云图）
    node_dir = cfg.get("out_dir") or os.path.join(HERE, "results")

    directions = cfg.get("directions") or DIRS_DEFAULT
    g_levels = cfg.get("g_levels") or [2, 3]
    mass_load = float(cfg.get("mass_load", 200.0))
    mass_arm = float(cfg.get("mass_arm", 27.0))

    rows = []
    total = len(directions) * len(g_levels)
    n = 0
    for key, vec in directions:
        dx, dy, dz = float(vec[0]), float(vec[1]), float(vec[2])
        for g in g_levels:
            n += 1
            Fload = mass_load * g * G_ACC / 1000.0     # N，外载面力
            Fself = mass_arm * g * G_ACC / 1000.0      # N，自重体力
            for ax, d in ((0, dx), (1, dy), (2, dz)):
                fp[ax].Value = d * Fload
                fdp[ax].Value = d * Fself
            t = time.time()
            case.Compute()
            tag = "%s_g%s" % (key, _gkey(g))
            vm, disp = _read_max(case, folder, tag=tag, save_dir=node_dir)
            err = read_error(an)
            row = dict(name=key, g=g, Fload=Fload, Fself=Fself,
                       mises=vm, disp=disp, err=err, sec=round(time.time() - t, 1),
                       tag=tag)
            rows.append(row)
            emit("[CATIA %d/%d] %-9s g%g  mises=%.3f MPa  disp=%.5f mm  err=%s  (%.1fs)"
                 % (n, total, key, g, vm, disp, ("%.2f%%" % err) if err is not None else "—", row["sec"]))
    return rows


def compare(rows, cfg, results_dir=None):
    """读取自研 results/res_<key>_g<g>.npz，生成与 CATIA 的对标行。"""
    import glob
    results_dir = results_dir or cfg.get("out_dir") or os.path.join(HERE, "results")
    out = []
    for r in rows:
        pat = os.path.join(results_dir, "res_%s_g%s.npz" % (r["name"], _gkey(r["g"])))
        if not os.path.exists(pat):
            cand = glob.glob(os.path.join(results_dir, "res_%s_g%s*" % (r["name"], _gkey(r["g"]))))
            if not cand:
                out.append(dict(r, self_vm=None, self_u=None, vm_ratio=None, u_ratio=None, note="无自研结果"))
                continue
            pat = cand[0]
        z = np.load(pat, allow_pickle=True)
        vm_self = float(np.max(z["vm"])) if "vm" in z.files else None
        u = z["u"] if "u" in z.files else None
        u_self = float(np.sqrt((np.asarray(u).reshape(-1, 3) ** 2).sum(axis=1)).max()) if u is not None else None
        out.append(dict(
            r,
            self_vm=vm_self, self_u=u_self,
            vm_ratio=(r["mises"] / vm_self) if vm_self else None,
            u_ratio=(r["disp"] / u_self) if u_self else None,
        ))
    return out


def _gkey(g):
    return str(int(g)) if float(g).is_integer() else str(g)


def save_compare(cmp_rows, out_dir):
    """把对标表写 JSON + CSV 到 out_dir，返回文件路径。"""
    os.makedirs(out_dir, exist_ok=True)
    jp = os.path.join(out_dir, "catia_compare.json")
    cp = os.path.join(out_dir, "catia_compare.csv")
    with open(jp, "w", encoding="utf-8") as f:
        json.dump(cmp_rows, f, ensure_ascii=False, indent=2)
    with open(cp, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["工况", "g", "CATIA应力MPa", "自研应力MPa", "应力比",
                    "CATIA位移mm", "自研位移mm", "位移比", "ErrorRate%"])
        for r in cmp_rows:
            w.writerow([r["name"], r["g"], "%.3f" % r["mises"],
                        ("%.3f" % r["self_vm"]) if r.get("self_vm") else "",
                        ("%.3f" % r["vm_ratio"]) if r.get("vm_ratio") else "",
                        "%.5f" % r["disp"],
                        ("%.5f" % r["self_u"]) if r.get("self_u") else "",
                        ("%.3f" % r["u_ratio"]) if r.get("u_ratio") else "",
                        ("%.2f" % r["err"]) if r.get("err") is not None else ""])
    return jp, cp


def precheck(doc_name=DEFAULT_ANALYSIS_DOC):
    """只读自检：不启动/不修改任何东西，返回 (ok, messages)。

    messages 逐条列出 CATIA 实例、分析文档、力参数、云图是否就绪，
    供界面在对标前给出明确提示，而不是让用户对着灰按钮或晦涩报错猜。
    """
    msgs = []
    try:
        pythoncom.CoInitialize()
        app = gencache.EnsureDispatch(wc.GetActiveObject("CATIA.Application"))
        msgs.append("✓ 已连接正在运行的 CATIA 实例")
    except Exception:
        msgs.append("✗ 未找到正在运行的 CATIA（请先打开 CATIA V5）")
        return False, msgs
    D = gencache.EnsureDispatch(app.Documents)
    try:
        an_doc = gencache.EnsureDispatch(D.Item(doc_name))
        msgs.append("✓ 已找到分析文档 %s" % doc_name)
    except Exception:
        msgs.append("✗ 找不到分析文档 %s（打开或建好后再试；或用环境变量 CATIA_ANALYSIS_DOC 指定实际名）" % doc_name)
        return False, msgs
    try:
        an = gencache.EnsureDispatch(an_doc.Analysis)
        fp, fdp = find_force_params(an)
        if len(fp) == 3:
            msgs.append("✓ 外载分布力(Distributed Force)已建")
        else:
            msgs.append("✗ 外载分布力分量不齐(%d/3)" % len(fp))
        if len(fdp) == 3:
            msgs.append("✓ 自重体力(Force Density)已建")
        else:
            msgs.append("✗ 自重体力分量不齐(%d/3)，需在 Loads 下建 Force Density 并挂整零件" % len(fdp))
    except Exception as e:
        msgs.append("✗ 读取分析力参数失败：%s" % e)
    model = gencache.EnsureDispatch(an.AnalysisModels.Item(1))
    case = gencache.EnsureDispatch(model.AnalysisCases.Item(1))
    imgs = get_images(case)
    if len(imgs) >= 2:
        msgs.append("✓ 已点出应力/位移云图(%d)" % len(imgs))
    else:
        msgs.append("✗ 云图不足(%d/2)，需在 Static Case Solution 下点出 von Mises stress 与 Translational displacement" % len(imgs))
    ok = all(m.startswith("✓") for m in msgs[1:])
    return ok, msgs


def run(cfg, progress=None, doc_name=None):
    """一键：跑 CATIA -> 对标 -> 存表。返回 (cmp_rows, json_path, csv_path)。"""
    rows = run_catia(cfg, doc_name=doc_name, progress=progress)
    cmp_rows = compare(rows, cfg)
    out_dir = cfg.get("out_dir") or os.path.join(HERE, "results")
    jp, cp = save_compare(cmp_rows, out_dir)
    return cmp_rows, jp, cp


def save_archive(path, doc_name=None):
    """把当前分析文档另存为一份档案 CATAnalysis，供以后直接打开复用。

    须在用户点出两个云图后调用，这样存盘档案带云图，
    下次 open_archive 打开即可直接截图/跑工况，无需重建和重点云图。
    返回实际保存路径。
    """
    pythoncom.CoInitialize()
    app = wc.dynamic.Dispatch(wc.GetActiveObject("CATIA.Application"))
    Docs = wc.dynamic.Dispatch(app.Documents)
    an_doc = None
    if doc_name:
        try:
            an_doc = wc.dynamic.Dispatch(Docs.Item(doc_name))
        except Exception:
            pass
    if an_doc is None:
        for i in range(1, Docs.Count + 1):
            d = wc.dynamic.Dispatch(Docs.Item(i))
            try:
                if d.Name.lower().endswith(".catanalysis"):
                    an_doc = d
                    break
            except Exception:
                pass
    if an_doc is None:
        raise RuntimeError("找不到分析文档，无法存档案")
    folder = os.path.dirname(os.path.abspath(path))
    if folder and not os.path.isdir(folder):
        os.makedirs(folder, exist_ok=True)
    target = os.path.normcase(os.path.abspath(path))
    try:
        current = os.path.normcase(os.path.abspath(an_doc.FullName))
    except Exception:
        current = ''
    if current == target:
        # 已是该档案路径：直接 Save()，不会弹“另存为/激活其他文档”确认框。
        an_doc.Save()
    else:
        # 首次存到新路径：CATIA 会弹一次确认框（“激活其他文档保存操作”），
        # 该模态框会阻塞 COM，需用户在 CATIA GUI 点“是”后才能返回。
        an_doc.SaveAs(path)
    return an_doc.FullName


def open_archive(path, progress=None):
    """打开一份已存盘的分析档案 CATAnalysis，返回文档名。

    若已打开同名文档则直接复用，不重复打开。
    """
    def emit(s):
        if progress:
            progress(s)
    if not os.path.exists(path):
        raise RuntimeError("档案文件不存在：%s" % path)
    pythoncom.CoInitialize()
    app = wc.dynamic.Dispatch(wc.GetActiveObject("CATIA.Application"))
    Docs = wc.dynamic.Dispatch(app.Documents)
    base = os.path.basename(path)
    for i in range(1, Docs.Count + 1):
        try:
            if wc.dynamic.Dispatch(Docs.Item(i)).Name.lower() == base.lower():
                emit("  档案已在 CATIA 打开：%s" % base)
                return base
        except Exception:
            pass
    emit("  打开档案：%s" % path)
    d = wc.dynamic.Dispatch(Docs.Open(path))
    return wc.dynamic.Dispatch(d).Name


def archive_ready(doc_name=None):
    """检查当前分析文档是否云图就绪（可存档案）。返回 (ok, msgs)。"""
    return cloud_ready(doc_name=doc_name)


def default_cfg():
    return dict(mass_arm=27.0, mass_load=200.0, directions=DIRS_DEFAULT,
                g_levels=[2, 3], out_dir=os.path.join(HERE, "results"))


def main():
    if len(sys.argv) > 1:
        with open(sys.argv[1], encoding="utf-8") as f:
            cfg = json.load(f)
    else:
        cfg = default_cfg()
    print("CATIA CAE 对标：口径 mass_arm=%g kg, mass_load=%g kg, 方向%d, g=%s"
          % (cfg["mass_arm"], cfg["mass_load"], len(cfg["directions"]), cfg["g_levels"]))
    cmp_rows, jp, cp = run(cfg, progress=lambda s: print(s, flush=True))
    vr = [r["vm_ratio"] for r in cmp_rows if r.get("vm_ratio")]
    ur = [r["u_ratio"] for r in cmp_rows if r.get("u_ratio")]
    if vr:
        print("应力比(CATIA/自研)：中位 %.3f  范围 %.3f~%.3f" % (np.median(vr), min(vr), max(vr)))
    if ur:
        print("位移比(CATIA/自研)：中位 %.3f  范围 %.3f~%.3f" % (np.median(ur), min(ur), max(ur)))
    print("对标表：%s\nCSV：%s" % (jp, cp))


if __name__ == "__main__":
    main()
