"""Fetch only pinned voice components, using the same progress and TLS controls as OCR."""
from pathlib import Path
import tempfile

from PyQt6.QtCore import QUrl
from PyQt6.QtWidgets import QFileDialog, QMessageBox

from app.i18n import tr
from app.installerupdate import PackageTransfer, download_with_progress, installer_cache
from app.output import OperationCancelled
from app.progress import run_operation
from app.voicepack import PARTS, install


class VoiceTransfer(PackageTransfer):
    def valid_asset(self):
        return self.asset in PARTS

    def begin_download(self):
        self.begin_file(QUrl(self.asset.url))

    def fail(self, error):
        # Pinned upstream assets do not share the application installer's mirrors.
        self.finish(error)

    def publish_file(self):
        target = self.folder / self.asset.name
        self.partial.replace(target)
        return target


def install_voice(parent, *, local):
    try:
        if local:
            path, _ = QFileDialog.getOpenFileName(parent, tr('导入离线语音包'), '', tr('语音包 (*.zip)'))
            if not path:
                return False
            source = Path(path)
            _install(parent, source, parts=False)
        else:
            folder = installer_cache()
            folder.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix='voice-', dir=folder) as tmp:
                for i, part in enumerate(PARTS, 1):
                    path, error = download_with_progress(
                        VoiceTransfer, part, tmp, parent,
                        tr('下载自然女声') + f' ({i}/{len(PARTS)})',
                        tr('只下载语音组件，不上传文档。完成后自动安装。'))
                    if error:
                        raise ValueError(error)
                    if not path:
                        return False
                _install(parent, Path(tmp), parts=True)
        return True
    except OperationCancelled:
        return False
    except (OSError, ValueError) as exc:
        QMessageBox.warning(parent, tr('未安装语音包'),
                            tr('可以继续用 Windows 语音，或导入已下载的语音包。') + '\n' + str(exc))
        return False


def _install(parent, source, *, parts):
    run_operation(parent, tr('安装语音包'),
                  lambda progress, cancel: install(source, parts=parts, progress=progress, cancel=cancel),
                  cancellable=True)
