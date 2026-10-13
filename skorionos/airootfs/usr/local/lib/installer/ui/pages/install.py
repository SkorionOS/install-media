"""GTK adapter for the shared deploy session and its progress events."""

import gi
gi.require_version('Gtk', '4.0')
from gi.repository import Gtk, GLib

from ...config import config
from ...engine import InstallPlan
from ..components.base import ExecutionPage, UIComponents


class InstallPage(ExecutionPage):
    """Display installation progress; the session owns all business work."""

    def get_title_text(self) -> str:
        return "安装系统"

    def get_initial_status_text(self) -> str:
        return "准备开始安装..."

    def get_initial_progress_text(self) -> str:
        return "等待中"

    def get_start_button_text(self) -> str:
        return "开始安装"

    def create_title(self) -> Gtk.Widget:
        title_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=config.scaled(10))
        title_box.set_halign(Gtk.Align.CENTER)
        icon = Gtk.Image.new_from_icon_name("system-software-install-symbolic")
        icon.set_pixel_size(config.scaled(48))
        title_box.append(icon)
        title_box.append(UIComponents.create_title(self.get_title_text()))
        return title_box

    def create(self) -> Gtk.Box:
        page_box = super().create()
        # Keep UI widget aliases used by the surrounding application.
        self.app.install_status_label = self.status_label
        self.app.install_progress_bar = self.progress_bar
        self.app.install_cancel_btn = self.cancel_btn
        self.app.install_start_btn = self.start_btn
        if getattr(self.app, 'install_completed', False):
            GLib.timeout_add(100, self._restore_success_state)
        else:
            self.start_execution()
        return page_box

    def execute(self):
        """Wait for deploy and shared post-install work before showing success."""
        plan = InstallPlan.from_app_state(self.app)
        self.app.plan = plan
        result = self.session.run_deploy(plan, log_file=self.log_file_path)
        if result.cancelled:
            self.app.install_completed = False
            self.on_execution_cancelled()
        elif result.returncode != 0:
            self.on_execution_error(f"安装失败 (退出码: {result.returncode})")
        else:
            self.app.install_completed = True
            self.on_execution_success()

    def _update_ui_on_success(self):
        self._stop_progress_pulse()
        self.update_progress(1.0, "完成")
        self.update_status("系统安装成功完成！", markup=False)
        self.append_log("\n[成功] 系统安装和后安装配置已完成。\n")
        self.show_buttons(back=False, cancel=False, exit=False, start=False)
        from .complete import CompletePage

        self.app.show_complete_page(
            CompletePage.STATUS_SUCCESS,
            "SkorionOS 已成功安装到您的设备",
            "请选择下一步操作",
        )
        return False

    def _update_ui_on_error(self, error_msg: str):
        self._stop_progress_pulse()
        self.append_log(f"\n[错误] {error_msg}\n")
        from .complete import CompletePage
        from ...flow import copy as flow_copy

        self.app.show_complete_page(
            CompletePage.STATUS_FAILED,
            flow_copy.COMPLETE_FAIL_SUMMARY,
            error_msg,
        )
        return False

    def _update_ui_on_cancelled(self):
        super()._update_ui_on_cancelled()
        self.update_status("安装已取消", markup=False)
        self.append_log("请查看日志并确认磁盘状态，再决定是否重试。\n")
        if self.start_btn:
            child = self.start_btn.get_child()
            if isinstance(child, Gtk.Box):
                widget = child.get_first_child()
                while widget:
                    if isinstance(widget, Gtk.Label):
                        widget.set_text("重试安装")
                        break
                    widget = widget.get_next_sibling()
        return False

    def on_continue_clicked(self, button):
        if self.execution_completed and not self.is_executing:
            self.app.show_page('complete')

    def _restore_success_state(self):
        """Restore display state without repeating post-install operations."""
        self.is_executing = False
        self.execution_completed = True
        self.execution_failed = False
        self.execution_cancelled = False
        self.update_status("安装已完成！", markup=False)
        self.update_progress(1.0, "完成")
        self.show_buttons(back=False, cancel=False, exit=False, start=False)
        if self._button_box and not self.continue_btn:
            self.continue_btn = UIComponents.create_button("继续", "go-next-symbolic")
            self.continue_btn.connect("clicked", self.on_continue_clicked)
            self._button_box.append(self.continue_btn)
        if self.continue_btn:
            self.continue_btn.set_visible(True)
        return False


def create_install_page(app):
    page = InstallPage(app)
    return page.create()
