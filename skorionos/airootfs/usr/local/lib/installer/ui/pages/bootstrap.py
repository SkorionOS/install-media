"""GTK adapter for the shared bootstrap session and its progress events."""

import os

import gi
gi.require_version('Gtk', '4.0')
from gi.repository import Gtk, GLib

from ...config import config
from ...engine import InstallPlan
from ...logger import get_logger
from ..components.base import ExecutionPage, UIComponents

logger = get_logger('bootstrap')


class BootstrapPage(ExecutionPage):
    """Display bootstrap progress without owning disk or lifecycle operations."""

    def get_title_text(self) -> str:
        return "正在初始化磁盘"

    def get_initial_status_text(self) -> str:
        return "准备初始化磁盘..."

    def get_initial_progress_text(self) -> str:
        return "准备中"

    def get_start_button_text(self) -> str:
        return "开始初始化"

    def create_title(self) -> Gtk.Widget:
        title_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=config.scaled(10))
        title_box.set_halign(Gtk.Align.CENTER)
        icon = Gtk.Image.new_from_icon_name("drive-harddisk-symbolic")
        icon.set_pixel_size(config.scaled(48))
        title_box.append(icon)
        title_box.append(UIComponents.create_title(self.get_title_text()))
        return title_box

    def create(self) -> Gtk.Box:
        page_box = super().create()
        if getattr(self.app, 'bootstrap_completed', False):
            GLib.timeout_add(100, self._restore_success_state)
        else:
            # Register the active session before navigation can leave this
            # page; a delayed start could otherwise launch after going back.
            self.start_execution()
        return page_box

    def execute(self):
        """Wait for bootstrap, local discovery and Steam preparation together."""
        plan = InstallPlan.from_app_state(self.app)
        self.app.plan = plan
        result = self.session.run_bootstrap(
            plan, holder=self.app, log_file=self.log_file_path,
        )
        if result.cancelled:
            self.app.bootstrap_completed = False
            self.on_execution_cancelled()
        elif result.returncode != 0:
            self.on_execution_error(f"frzr-bootstrap 失败 (退出码: {result.returncode})")
        else:
            self.app.bootstrap_completed = True
            self.on_execution_success()

    def _update_ui_on_success(self):
        super()._update_ui_on_success()
        self.update_status("磁盘初始化成功完成！", markup=False)
        self.append_log("\n点击下方「继续」按钮进入下一步\n")
        # Refresh only the GTK display; timezone detection/application belongs
        # to the session's lifecycle and has already finished in the worker.
        status_bar = getattr(self.app, 'status_bar', None)
        if status_bar is not None:
            status_bar.refresh_timezone()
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
        from .complete import CompletePage

        self.app.show_complete_page(
            CompletePage.STATUS_CANCELLED,
            "磁盘初始化已取消",
            "执行已停止，磁盘可能处于部分初始化状态。请查看日志后重新配置安装。",
        )
        return False

    def on_continue_clicked(self, button):
        if self.execution_completed and not self.is_executing:
            self.app.show_page('version')

    def _restore_success_state(self):
        """Restore display state without repeating lifecycle side effects."""
        self.is_executing = False
        self.execution_completed = True
        self.execution_failed = False
        self.execution_cancelled = False
        self.update_status("磁盘初始化完成", markup=False)
        self.update_progress(1.0, "完成")
        try:
            if os.path.exists(self.log_file_path):
                with open(self.log_file_path, 'r', encoding='utf-8', errors='replace') as fh:
                    self.append_log(fh.read())
        except OSError as exc:
            logger.warning("Could not reload bootstrap log: %s", exc)
        self.show_buttons(back=False, cancel=False, exit=False, start=False)
        if self._button_box and not self.continue_btn:
            self.continue_btn = UIComponents.create_button("继续", "go-next-symbolic")
            self.continue_btn.add_css_class("suggested-action")
            self.continue_btn.connect("clicked", self.on_continue_clicked)
            self._button_box.append(self.continue_btn)
        if self.continue_btn:
            self.continue_btn.set_visible(True)
        return False


def create_bootstrap_page(app):
    page = BootstrapPage(app)
    return page.create()
