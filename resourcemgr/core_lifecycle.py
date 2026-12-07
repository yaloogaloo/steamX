"""Coordinate existing core-file transactions with the verified Steam client."""

from .filesystem import ManagerError, target_path
from .steam_process import EXITING, RUNNING, STARTING, STOPPED, UNKNOWN


def steam_state(manager, steam, deployment_root=""):
    return steam.inspect((deployment_root, manager.settings()["C"]))


def enable_core(manager):
    manager.install_core()
    if not manager.core_deployment_intact(manager.core_deployment()):
        raise ManagerError("组件文件核验未通过，请刷新状态并检查部署目录。")
    return "核心组件已开启", []


def close_core(manager, steam, expected, progress):
    saved = manager.core_deployment()
    _, roots, receipts = saved
    if not roots:
        return "核心组件已关闭", []
    if manager.core_transaction_pending():
        raise ManagerError("仍有待恢复的文件事务，请先重新打开 steamX 并完成恢复。")
    client = steam_state(manager, steam, roots.get("C", ""))
    if client.status == UNKNOWN:
        raise ManagerError(f"无法确认 Steam 客户端。\n{client.detail}")
    if client != expected:
        raise ManagerError("Steam 状态或启动路径已变化，请刷新后重新操作。")
    paths = [target_path(item["root"], item["relative"]) for item in receipts]

    restart = client.status == RUNNING
    if restart:
        progress("正在退出 Steam……", EXITING)
        steam.exit(client)
    try:
        if restart:
            progress("正在等待文件释放……", STOPPED)
            steam.wait_files(paths)
            if not steam.stopped(client):
                raise ManagerError("Steam 在关闭操作期间重新出现，已停止移除。")
        progress("正在关闭核心组件……", client.status if not restart else STOPPED)
        manager.uninstall_core(verify=True)
        progress("正在核验组件状态……", STOPPED)
        _, roots, files = manager.core_deployment()
        if roots or files or manager.core_transaction_pending():
            raise ManagerError("关闭核验未通过，仍存在部署记录或待恢复事务。")
    except Exception as failure:
        if not restart:
            raise
        try:
            intact = manager.core_deployment_intact(saved)
        except Exception:
            intact = False
        if not intact:
            raise ManagerError(f"{failure}\n原部署完整性未获确认或仍有待恢复事务，请先核对组件状态。") from failure
        progress("正在重新启动 Steam……", STARTING)
        try:
            steam.start(client)
        except (OSError, ManagerError) as error:
            raise ManagerError(f"{failure}\n原部署已核验，Steam 恢复启动失败：{error}") from failure
        raise ManagerError(f"{failure}\n原部署已核验，Steam 已恢复运行。") from failure

    if restart:
        progress("正在重新启动 Steam……", STARTING)
        try:
            steam.start(client)
        except (OSError, ManagerError) as error:
            return "核心组件已关闭，Steam 启动失败", [f"核心组件已关闭。Steam 启动失败：{error}"]
        return "核心组件已关闭，Steam 已重新启动", []
    return "核心组件已关闭", []
