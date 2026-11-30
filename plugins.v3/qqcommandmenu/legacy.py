"""原生底部菜单发布编排，1.2入口复用；历史1.0协议回归同时覆盖此实现。"""
import hashlib
import json
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

from app.sdk.logging import logger
from app.sdk.plugin import _PluginBase

from .menu import build_menu
from .transport import MenuAPIError, menu_request

_RUN_LOCK = threading.Lock()


def notification_configs():
    from app.application.notification import get_notification_configs
    return [conf for conf in get_notification_configs()
            if getattr(conf, "type", None) == "qqbot" and getattr(conf, "enabled", False)]


def registered_commands():
    from app.application.commands import get_commands
    return get_commands()


def access_token(config):
    from app.modules.qqbot.api import get_access_token
    app_id, secret = config.get("QQ_APP_ID"), config.get("QQ_APP_SECRET")
    if not app_id or not secret:
        raise MenuAPIError("QQ配置缺少AppID或AppSecret")
    return get_access_token(str(app_id), str(secret))


def service_id(conf):
    return str(getattr(conf, "id", None) or conf.name)


class QQCommandMenu(_PluginBase):
    plugin_name = "QQ命令菜单下发"
    plugin_desc = "参考企微，按分类一次性下发QQ命令菜单。"
    plugin_icon = "Moviepilot_A.png"
    plugin_version = "1.0.0"
    plugin_author = "chenlu964"
    author_url = "https://github.com/chenlu964"
    plugin_config_prefix = "qqcommandmenu_"
    plugin_order = 51
    auth_level = 1

    def init_plugin(self, config=None):
        self.stop_service()
        self._status = "未执行；勾选机器人并开启一次性下发后保存"
        values = config if isinstance(config, dict) else {}
        raw = values.get("clients", [])
        self._clients = list(dict.fromkeys(item for item in raw if isinstance(item, str) and item)) if isinstance(raw, list) else []
        self._include_agent = values.get("include_agent") in (True, 1, "true", "True", "1")
        trigger = values.get("enabled") in (True, 1, "true", "True", "1")
        if not trigger:
            return
        run_id = uuid.uuid4().hex[:8]
        cancel = self._cancel = threading.Event()
        # 必须在任何外部请求之前持久化消费一次性触发，崩溃/重启也不自动重发。
        saved_payload = {"enabled": False, "clients": self._clients}
        if "panel_once" in values:
            saved_payload["panel_once"] = False
        if "include_agent" in values:
            saved_payload["include_agent"] = self._include_agent
        try:
            if self.update_config(saved_payload) is False:
                raise RuntimeError("一次性开关保存失败")
        except Exception as error:
            self._status = "未下发：无法关闭一次性开关，请重新保存配置"
            self._log(run_id, "配置失败", f"exception={type(error).__name__}；未调用QQ接口")
            return
        if not _RUN_LOCK.acquire(blocking=False):
            self._status = "未下发：已有菜单任务正在执行；开关已关闭，不自动重试"
            return
        summary = {"time": datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds"), "results": []}
        try:
            if not self._clients:
                raise ValueError("未选择QQ机器人")
            configs = {service_id(conf): conf for conf in notification_configs()}
            menu, skipped = build_menu(registered_commands(), include_agent=self._include_agent)
            count = sum(len(item["sub_menu_items"]) for item in menu["items"])
            self._log(run_id, "菜单生成", f"分类={len(menu['items'])}，命令={count}，包含智能体={self._include_agent}，跳过统计={json.dumps(skipped, ensure_ascii=False)}；QQ单聊上限10类×5项")
            summary.update(categories=[item["name"] for item in menu["items"]], commands=count, skipped=skipped)
            seen = set()
            for selected in self._clients:
                if cancel.is_set():
                    break
                conf = configs.get(selected)
                name = str(getattr(conf, "name", None) or "不可用的已选渠道")
                result = {"name": name, "status": "failed", "message": ""}
                summary["results"].append(result)
                if conf is None:
                    result["message"] = "渠道已删除、禁用或不是QQ；未请求接口"
                    continue
                try:
                    settings = conf.config or {}
                    app_id = str(settings.get("QQ_APP_ID") or "")
                    if not app_id or not settings.get("QQ_APP_SECRET"):
                        raise MenuAPIError("QQ配置缺少AppID或AppSecret")
                    app_key = hashlib.sha256(app_id.encode()).hexdigest()[:16]
                    if app_key in seen:
                        result.update(status="skipped", message="同一AppID已处理，不重复覆盖全局菜单")
                        continue
                    seen.add(app_key)
                    self._publish(settings, app_key, menu, run_id, result, cancel)
                except Exception as error:
                    # 上游token异常可能含敏感响应，不转写异常正文。
                    reason = str(error) if isinstance(error, MenuAPIError) else f"异常类型={type(error).__name__}，详见步骤"
                    result["message"] = reason
                    self._log(run_id, "渠道失败", reason)
            statuses = [item["status"] for item in summary["results"]]
            self._status = f"下发结束：成功={statuses.count('success')}，跳过={statuses.count('skipped')}，失败={statuses.count('failed')}；一次性开关已关闭"
        except Exception as error:
            known = {"未选择QQ机器人", "命令注册表格式不兼容", "没有可生成菜单的分类命令，保留原线上菜单"}
            reason = str(error) if isinstance(error, ValueError) and str(error) in known else type(error).__name__
            self._status = "未下发：" + reason
            self._log(run_id, "任务失败", f"exception={type(error).__name__}；开关已关闭，不自动重试")
        finally:
            summary["summary"] = self._status
            try:
                self.save_data("last_run", summary)
            except Exception as error:
                self._log(run_id, "结果保存失败", f"exception={type(error).__name__}；不重发菜单")
            _RUN_LOCK.release()

    def _publish(self, settings, app_key, menu, run_id, result, cancel):
        # 持久化限频：同一实例同一机器人至少间隔13秒，避免超过PUT 5次/分钟。
        rate_key = "rate_" + app_key
        previous = self.get_data(rate_key)
        now = time.time()
        if isinstance(previous, (int, float)) and now - previous < 13:
            result.update(status="skipped", message="操作间隔不足13秒，请稍后重新勾选下发")
            return
        self.save_data(rate_key, now)
        token = access_token(settings)
        report = lambda text: self._log(run_id, "QQ接口", text)
        current = menu_request("GET", token, report=report)
        if cancel.is_set():
            raise MenuAPIError("任务已停止，未覆盖线上菜单")
        if current["menu"] == menu:
            result.update(status="skipped", message="线上菜单与本次生成内容一致，无需更新")
            return
        backups_key = "backups_" + app_key
        history = self.get_data(backups_key)
        history = history if isinstance(history, list) else []
        backup = {"time": datetime.now(timezone.utc).isoformat(), "version": current["version"], "menu": current["menu"]}
        self.save_data(backups_key, (history + [backup])[-5:])
        self._log(run_id, "菜单备份", "原全局菜单已持久化，保留最近5份；不输出内容，不自动恢复或删除")
        if cancel.is_set():
            raise MenuAPIError("任务已停止，未覆盖线上菜单")
        updated = menu_request("PUT", token, {"menu": menu}, report)
        version = updated['version'] if updated['version'] is not None else "未提供（可选元数据）"
        result.update(status="success", message=f"QQ已接受菜单更新，版本={version}；展示以客户端为准")
        self._log(run_id, "下发成功", f"菜单版本={version}；位置=聊天输入框旁；未发送聊天消息、未执行命令")

    @staticmethod
    def _log(run_id, stage, message):
        logger.info(f"[QQ菜单:{run_id}] [{stage}] {message}")

    def stop_service(self):
        self._enabled = False
        if getattr(self, "_cancel", None) is not None:
            self._cancel.set()

    def get_state(self):
        return False

    @staticmethod
    def get_command():
        return []

    def get_api(self):
        return []

    def get_form(self):
        try:
            options = [{"title": conf.name, "value": service_id(conf)} for conf in notification_configs()]
        except Exception:
            options = []
        return [{"component": "VForm", "content": [
            {"component": "VSwitch", "props": {"model": "enabled", "label": "下发菜单（仅执行一次）"}},
            {"component": "VSelect", "props": {"model": "clients", "label": "生成命令菜单的QQ机器人", "items": options,
                "multiple": True, "chips": True, "closableChips": True}},
            {"component": "VAlert", "props": {"type": "info", "variant": "tonal",
                "text": "按企微规则生成前3类、每类5项。保存后开关自动关闭，保留所选机器人。会覆盖其QQ单聊全局菜单并先备份；QQ点击填入指令后需发送，权限由宿主检查。"}}
        ]}], {"enabled": False, "clients": []}

    def get_page(self):
        try:
            data = self.get_data("last_run") or {}
        except Exception:
            data = {}
        text = getattr(self, "_status", "一次性插件，无后台任务")
        if data.get("summary"):
            text = data["summary"] + "（" + str(data.get("time", "")) + "）"
        page = [{"component": "VAlert", "props": {"type": "info", "text": text}}]
        for result in data.get("results", []):
            page.append({"component": "VAlert", "props": {"type": "warning" if result["status"] == "failed" else "info",
                "text": result["name"] + "：" + result["message"]}})
        return page
