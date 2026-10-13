"""One-shot install operation and lifecycle shared by GTK and Textual.

UI adapters own only dispatch/rendering and translating user input into plans.
The final event is emitted after subprocess-tree exit and lifecycle completion.
"""
from dataclasses import replace
import threading
from .bootstrap import BootstrapService
from .deploy import DeployService
from .events import EventKind, ProgressEvent
from .runner import RunResult, CommandRunner
from ..network.core import Cancelled as NetworkCancelled


class InstallerSession:
    _execution_lock = threading.Lock()

    def __init__(self, on_event=None):
        self.on_event = on_event or (lambda event: None)
        self._lock = threading.RLock()
        self._service = None
        self._cancel_requested = False
        self._cancel_event = threading.Event()
        self.state = 'idle'

    @property
    def process(self):
        return self._service.process if self._service else None

    def _emit(self, event):
        # Rendering failures cannot detach an owned destructive operation.
        try:
            self.on_event(event)
        except Exception:
            pass

    def _service_event(self, event):
        if event.kind != EventKind.FINISHED:
            self._emit(event)

    def cancel(self):
        with self._lock:
            if self.state in ('succeeded', 'failed', 'cancelled'):
                return self.state
            self._cancel_requested = True
            self._cancel_event.set()
            if self._service:
                return self._service.cancel()
            self._emit(ProgressEvent(kind=EventKind.STATE, stage='cancel_pending',
                                     message='取消已请求，正在等待安全边界和进程退出'))
            return 'requested'

    def _run(self, plan, kind, *, holder=None, log_file=None):
        from ..flow.lifecycle import (prepare_live_timezone, after_bootstrap_success,
                                      apply_advanced_options, after_deploy_success)
        with self._lock:
            if self.state != 'idle':
                raise RuntimeError('InstallerSession is one-shot; operation already started')
            self.state = 'running'
            self._service = (BootstrapService if kind == 'bootstrap' else DeployService)(self._service_event)
            if self._cancel_requested:
                self._service.cancel()
        log = lambda msg: self._emit(ProgressEvent.log(msg + '\n'))
        acquired = self._execution_lock.acquire(blocking=False)
        try:
            if not acquired:
                raise RuntimeError('Another installer operation is still running')
            if self._cancel_requested:
                result = RunResult(130, [], cancelled=True)
            else:
                # Shared plan validation precedes any preparation side effects.
                errors = plan.validate_for_bootstrap() if kind == 'bootstrap' else plan.validate_for_deploy()
                if errors:
                    raise ValueError('; '.join(errors))
                if kind == 'bootstrap':
                    prepare_live_timezone(holder)
                else:
                    if plan.source == 'online' and not CommandRunner.dry_run_enabled():
                        from ..network.core import get_network_service
                        network = get_network_service()
                        network.set_offline(False)
                        snapshot = network.refresh(force=True, cancel=self._cancel_event)
                        if not self._cancel_requested:
                            if snapshot.source_reachable is False:
                                raise RuntimeError('安装源预检失败，请检查网络或选择本地镜像')
                            if snapshot.internet is not True:
                                log('互联网状态未知或未确认；将由实际安装源请求判定，不以此推断源不可达。')
                    if not self._cancel_requested:
                        apply_advanced_options(plan.advanced, log=log)
                result = self._service.run(plan, log_file=log_file)
                if result.returncode == 0 and not result.cancelled:
                    # A late request stops subsequent lifecycle phases; do not
                    # describe completed partition writes as rolled back.
                    if self._cancel_requested:
                        result = replace(result, returncode=130, cancelled=True)
                        log('当前命令已完成；已停止后续步骤。磁盘更改不会回滚。')
                    else:
                        self._emit(ProgressEvent.stage('finalizing', '正在完成后续配置；取消将在当前步骤完成后生效'))
                        if kind == 'bootstrap':
                            after_bootstrap_success(holder, log=log, on_progress=lambda ratio, label: self._emit(ProgressEvent.progress(ratio, label)))
                        else:
                            after_deploy_success(log=log)
                        if self._cancel_requested:
                            result = replace(result, returncode=130, cancelled=True)
                            log('当前配置步骤已完成；已停止继续操作。已完成的更改不会回滚。')
        except NetworkCancelled:
            # Network preflight is read-only and has not spawned frzr yet.
            result = RunResult(130, [], cancelled=True)
            log('网络预检已取消，尚未开始系统部署。')
        except Exception as exc:
            result = RunResult(1, [], output=str(exc))
            log(str(exc))
        finally:
            if acquired:
                self._execution_lock.release()
        with self._lock:
            self.state = 'cancelled' if result.cancelled else ('succeeded' if result.returncode == 0 else 'failed')
        error = '已在安全边界停止，已完成的更改不会回滚' if result.cancelled else (result.output if result.returncode else None)
        self._emit(ProgressEvent.finished(self.state == 'succeeded', error, cancelled=result.cancelled))
        return result

    def run_bootstrap(self, plan, *, holder, log_file=None):
        return self._run(plan, 'bootstrap', holder=holder, log_file=log_file)

    def run_deploy(self, plan, *, log_file=None):
        return self._run(plan, 'deploy', log_file=log_file)
