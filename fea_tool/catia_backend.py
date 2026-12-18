# -*- coding: utf-8 -*-
"""CATIA V5 (B32 / V5-6R2022) 原生 CAE 接入 —— 已实测通过的骨架（PoC 第一阶段）。

设计原则
--------
* 只绑定**当前正在运行**的 CATIA 实例（GetActiveObject），绝不 Dispatch 新建实例，
  避免启动到机器上其它版本的 CATIA。
* 路径全部走 ASCII 临时目录（E:\\catia_poc 之类）；用户工程路径含 ☆ 和中文，
  CATIA 批处理容易卡在对话框。
* 每一步都可单独调用、可单独排错，不要在脚本里一次性跑完整流程。

已实测通过的能力（2026-12-16，B32 5.32.0.21169，运行中实例）
----------------------------------------------------------
1. attach()                 绑定运行中的 B32，FullName 校验版本。
2. open_step(path)          Documents.Open(stp) 直接把 STEP 读成 CATPart（约 1.2s）。
3. new_analysis(app)        Documents.Add("Analysis") + StartWorkbench("GPSCfg")，
                            自动生成 Finite Element Model.1 / Static Case。
4. import_part(an, pd)      an.Import(pd) 把零件挂进分析文档。**注意**：本机实测
                            该调用会抛 com_error(-2147352567)「方法 Import 失败」，
                            但后验发现其实已导入成功：Properties.1 出现 3D Property.1，
                            Nodes and Elements 下出现
                            「OCTREE Tetrahedron Mesh.1 : <零件名>」，
                            Static Case 带 Restraints.1 / Loads.1 / Static Case Solution.1 /
                            Sensors.1(Energy, Global Error Rate (%))。
                            所以必须用 status(an) 后验，不能只看有没有抛异常。
5. status(an)               递归列出集合/实体，用于后验。

尚未打通（下次继续，按顺序）
---------------------------
A. Selection.Search("Topology.Face,sel") / "Type=Topology.Face,all" 在本机运行实例上
   一律 com_error(-2147352567)「方法 Search 失败」；新建空白 Part+Pad 也一样，不是
   模型问题。可能原因：该 CATIA 会话 UI 状态被早先卡死的对话框污染，需要用户手动
   重启 CATIA 后再试；或改用其它方式取 B-Rep 面 Reference（Publications /
   录制的 CreateReferenceFromName 串）。没有面 Reference 就没法做 SAMClamp /
   SAMForce 的 AddSupportFromReference。
B. 材料：Documents.Read/Open("...\\startup\\materials\\Catalog.CATMaterial") 会卡死
   （复制到本地 ASCII 目录也一样，90s 无返回，但 CATIA 之后仍可响应其它 COM 调用）。
   备选路线：从用户已打开且有材料的文档里取 Material 对象，或手工先给零件指定材料。
   分析集里 Entities.Add("SAMUserMaterial") 能建出 User Material.1，但没有
   BasicComponents（必须 ApplyMaterialOnUserMaterial 给它挂一个目录材料后才有值）。
C. 保存 Part：对 STEP 转出来的 Part460.CATPart 调 SaveAs("...\\model.CATPart") 卡死
   >170s 且不落盘。备选：Document.ExportData 或先解决 A/B 再处理。
D. 求解前还要：把网格尺寸写入参数
   Nodes and Elements\\OCTREE Tetrahedron Mesh.1 : <零件名>\\Mesh Size
   （经 AnalysisManager.Parameters 遍历找到后 .Value = 9），再 MyCase.Compute，
   最后读 Parameters 里 Energy / Global Error Rate (%) 的 .Value。

临时文档清理：每次验证新建的文档（Analysis1.CATAnalysis / Part460.CATPart 等）在
结束时要 d.Saved=True; d.Close()，不要影响用户原有的 803 个文档与会话。
"""
import sys
import time

import pythoncom
import win32com.client as wc

EXPECTED_DIR = "B32"          # V5-6R2022 = B32，别绑定到 B26/B28/B33
CATALOG = r"D:\Program Files\Dassault Systemes\B32\win_b64\startup\materials\Catalog.CATMaterial"


def attach():
    """绑定正在运行的 CATIA，并确认是 B32（V5-6R2022）。"""
    app = wc.dynamic.Dispatch(wc.GetActiveObject("CATIA.Application"))
    full = str(app.FullName)
    if EXPECTED_DIR not in full:
        raise RuntimeError("当前 CATIA 不是 B32：%s" % full)
    return app


def find_doc(app, name):
    return wc.dynamic.Dispatch(app.Documents.Item(name))


def open_step(app, step_path):
    """打开 STEP（CATIA 自动转 CATPart）。返回 Document，调用后活动文档变为该 Part。"""
    t = time.time()
    pd = wc.dynamic.Dispatch(app.Documents.Open(step_path))
    print("opened %s as %s in %.1fs" % (step_path, pd.Name, time.time() - t))
    return pd


def new_analysis(app):
    """新建 CATAnalysis 文档并确保处于 GPSCfg（Generative Structural Analysis）。"""
    adoc = wc.dynamic.Dispatch(app.Documents.Add("Analysis"))
    if app.GetWorkbenchId() != "GPSCfg":
        app.StartWorkbench("GPSCfg")
    return adoc


def import_part(an, part_doc):
    """把 Part 文档挂进分析文档。本机 Import 会抛异常但实际成功，故吞掉异常后由 status 校验。"""
    try:
        an.Import(part_doc)
    except Exception as e:  # noqa: BLE001 - 已知非致命，见模块说明第 4 条
        print("Import raised (expected, verify with status):", repr(e)[:120])
    ld = wc.dynamic.Dispatch(an.LinkedDocuments)
    return [wc.dynamic.Dispatch(ld.Item(i)).Name for i in range(1, ld.Count + 1)]


def _dump_sets(sets, indent="  "):
    for i in range(1, sets.Count + 1):
        try:
            s = wc.dynamic.Dispatch(sets.Item(i, 3))   # 3 = catAnalysisSetSearchAll
        except Exception as e:  # noqa: BLE001
            print(indent, "item err", repr(e)[:100])
            return
        info = ""
        try:
            ents = wc.dynamic.Dispatch(s.AnalysisEntities)
            info += " entities=%d" % ents.Count
            for k in range(1, ents.Count + 1):
                e = wc.dynamic.Dispatch(ents.Item(k))
                info += " [%s]" % e.Name
        except Exception as ex:  # noqa: BLE001
            info += " entERR " + repr(ex)[:60]
        print(indent + "set:", s.Name, info)
        try:
            subs = wc.dynamic.Dispatch(s.AnalysisSets)
            if subs.Count:
                _dump_sets(subs, indent + "    ")
        except Exception:  # noqa: BLE001
            pass


def status(app):
    """打印指定分析文档的模型 / 集合 / 工况 / 链接文档。"""
    adoc = wc.dynamic.Dispatch(app.ActiveDocument)
    an = wc.dynamic.Dispatch(adoc.Analysis)
    ld = wc.dynamic.Dispatch(an.LinkedDocuments)
    print("doc:", adoc.Name, "| workbench:", app.GetWorkbenchId())
    print("linked:", [wc.dynamic.Dispatch(ld.Item(i)).Name for i in range(1, ld.Count + 1)])
    models = wc.dynamic.Dispatch(an.AnalysisModels)
    for mi in range(1, models.Count + 1):
        m = wc.dynamic.Dispatch(models.Item(mi))
        print("model", mi, m.Name)
        _dump_sets(wc.dynamic.Dispatch(m.AnalysisSets))
        cases = wc.dynamic.Dispatch(m.AnalysisCases)
        for ci in range(1, cases.Count + 1):
            c = wc.dynamic.Dispatch(cases.Item(ci))
            print("  case:", c.Name)
            _dump_sets(wc.dynamic.Dispatch(c.AnalysisSets), "      ")


if __name__ == "__main__":
    pythoncom.CoInitialize()
    app = attach()
    print("CATIA:", app.FullName, "| active:", app.ActiveDocument.Name, "| wb:", app.GetWorkbenchId())
    if len(sys.argv) > 1:
        pd = open_step(app, sys.argv[1])
        adoc = new_analysis(app)
        an = wc.dynamic.Dispatch(adoc.Analysis)
        print("linked after import:", import_part(an, pd))
        status(app)
