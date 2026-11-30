"""一次性发布QQ聊天输入框旁的原生菜单，不安装消息控制回调。"""
from . import legacy as _native
from . import panels as _panels


class QQCommandMenu(_native.QQCommandMenu):
    plugin_version = "3.0.0"
    plugin_desc = "原生菜单与斜杠指令面板，一次下发，无需常驻。"
    plugin_author = "chenlu964"
    author_url = "https://github.com/chenlu964"

    def init_plugin(self, config=None):
        # 1.1的enabled代表常驻，不得在升级时解释为发布授权。
        if isinstance(config, dict) and "send_once" in config:
            self.stop_service()
            migrated = {"enabled": False, "clients": config.get("clients", [])}
            if self.update_config(migrated) is False:
                self._status = "迁移配置保存失败；未调用QQ，请重新保存"
                return
            super().init_plugin(migrated)
            self._status = "已切回原生菜单；请勾选一次性下发后保存，不自动执行旧配置"
            return
        values = config if isinstance(config, dict) else {}
        panel_trigger = values.get("panel_once") in (True, 1, "true", "True", "1")
        include_agent = values.get("include_agent") in (True, 1, "true", "True", "1")
        if panel_trigger:
            raw = values.get("clients", [])
            clients = list(dict.fromkeys(item for item in raw if isinstance(item, str) and item)) if isinstance(raw, list) else []
            # 在菜单或面板的任何网络请求之前一起消费本次触发，保留长期选项。
            saved = {"enabled": False, "panel_once": False, "clients": clients}
            if "include_agent" in values:
                saved["include_agent"] = include_agent
            try:
                if self.update_config(saved) is False:
                    raise RuntimeError("配置保存失败")
            except Exception as error:
                self.stop_service()
                self._status = "未下发：无法关闭一次性开关"
                self._log("config", "配置失败", f"exception={type(error).__name__}；未调用QQ")
                return
        super().init_plugin(config)
        if panel_trigger:
            self._run_panels()

    def _run_panels(self):
        run_id = _native.uuid.uuid4().hex[:8]
        cancel = self._cancel = _native.threading.Event()
        if not _native._RUN_LOCK.acquire(blocking=False):
            self._status = "面板未下发：已有发布任务；开关已关闭"
            return
        results = []
        try:
            desired, skipped = _panels.build_panel(_native.registered_commands())
            self._log(run_id, "面板生成", f"命令={len(desired['items'])}，超长命令跳过={skipped}；仅包含核心内置命令、站点签到与快捷指令（上限20条），不截断命令")
            if skipped:
                self._log(run_id, "面板长度限制", "名称即填入指令，最多14计数字符；超长命令仍可用原生菜单/手动发送")
            if not self._clients:
                raise _native.MenuAPIError("未选择QQ机器人")
            configs = {_native.service_id(conf): conf for conf in _native.notification_configs()}
            seen = set()
            for selected in self._clients:
                if cancel.is_set():
                    break
                conf = configs.get(selected)
                result = {"name": str(getattr(conf, "name", None) or "不可用的已选渠道"), "status": "failed", "message": ""}
                results.append(result)
                try:
                    if conf is None:
                        raise _native.MenuAPIError("渠道已删除、禁用或不是QQ；未请求接口")
                    settings = conf.config or {}
                    app_id = str(settings.get("QQ_APP_ID") or "")
                    if not app_id or not settings.get("QQ_APP_SECRET"):
                        raise _native.MenuAPIError("QQ配置缺少AppID或AppSecret")
                    app_key = _native.hashlib.sha256(app_id.encode()).hexdigest()[:16]
                    if app_key in seen:
                        result.update(status="skipped", message="同一AppID已处理，不重复发布面板")
                        continue
                    seen.add(app_key)
                    token = _native.access_token(settings)
                    report = lambda text: self._log(run_id, "指令面板", text)
                    status, message = _panels.publish_panel(self, token, app_key, desired, cancel, report)
                    result.update(status=status, message=message + f"；超长指令跳过={skipped}")
                except Exception as error:
                    reason = str(error) if isinstance(error, _native.MenuAPIError) else "异常类型=" + type(error).__name__
                    result["message"] = reason
                    self._log(run_id, "面板渠道失败", reason)
        except Exception as error:
            reason = str(error) if isinstance(error, _native.MenuAPIError) else "异常类型=" + type(error).__name__
            self._log(run_id, "面板任务失败", reason)
            results.append({"name": "指令面板", "status": "failed", "message": reason})
        finally:
            summary = "面板结束：" + "，".join(f"{label}={sum(item['status'] == state for item in results)}"
                for label, state in (("成功", "success"), ("跳过", "skipped"), ("失败", "failed")))
            self._status = summary + "；一次性开关已关闭"
            try:
                self.save_data("panel_last_run", {"summary": self._status, "results": results})
            except Exception as error:
                self._log(run_id, "面板结果保存失败", "异常类型=" + type(error).__name__ + "；不自动重发")
            _native._RUN_LOCK.release()

    def get_form(self):
        form, defaults = super().get_form()
        content = form[0]["content"]
        content[0]["props"]["label"] = "下发原生菜单（仅执行一次）"
        content.insert(1, {"component": "VSwitch", "props": {"model": "panel_once", "label": "下发指令面板（仅执行一次）"}})
        content.insert(2, {"component": "VSwitch", "props": {"model": "include_agent", "label": "底部菜单包含智能体"}})
        content[-1]["props"]["text"] = ("原生菜单与指令面板开关独立、保存后自动关闭。底部菜单为全量覆盖（先备份最近5份），"
            "仅包含核心内置命令与站点签到（不生成其他插件菜单），管理超5项自动拆出更多管理，智能体可单独开关；"
            "指令面板下发核心短命令、站点签到及/ai、/noai、/apply，仅更新本插件标记面板，不删除其他面板。执行权限仍由宿主检查。")
        defaults["panel_once"] = False
        defaults["include_agent"] = False
        return form, defaults

    def get_page(self):
        page = super().get_page()
        try:
            data = self.get_data("panel_last_run") or {}
        except Exception:
            data = {}
        if data.get("summary"):
            page.append({"component": "VAlert", "props": {"type": "info", "text": data["summary"]}})
        for result in data.get("results", []):
            page.append({"component": "VAlert", "props": {"type": "warning" if result["status"] == "failed" else "info",
                "text": result["name"] + "：" + result["message"]}})
        return page
