import argparse
import sys
import tempfile
from pathlib import Path

from PySide6.QtWidgets import QApplication

from .. import tuner
from ..state import Paths
from .client import Client, HelperClient, LocalClient
from .window import MainWindow


def fake_client(directory: Path) -> Client:
    from ..config import Config
    from ..fake import FakeHardware, FakeStress, FakeTuning, fake_service
    from ..helper import Helper

    hw = FakeHardware()

    paths = Paths(directory, directory)
    tuning = FakeTuning(hw, paths)
    boot = fake_service(hw, paths)
    helper = Helper(hw, paths, FakeStress(), lambda: [], Config, boot, tuning)
    original = helper.status

    def status(args):
        hw.sleep(1)  # the fake's clock only moves when something sleeps
        tuning.advance()
        return original(args)

    helper.operations["status"] = status
    return LocalClient(helper)


def main() -> int:
    parser = argparse.ArgumentParser(prog="x99oc", description="X99 overclocking")
    parser.add_argument("--fake", action="store_true", help="use a fake CPU; needs no root")
    parser.add_argument(
        "--if-tuning", action="store_true", help="exit unless auto tuning is running (for login)"
    )
    args, qt_args = parser.parse_known_args()
    # Checked from the record on disk, so that no password is asked for when there is no run.
    if args.if_tuning and not tuner.active(Paths()):
        return 0
    app = QApplication([sys.argv[0], *qt_args])
    app.setDesktopFileName("x99oc")
    with tempfile.TemporaryDirectory() as tmp:
        client = fake_client(Path(tmp)) if args.fake else HelperClient()
        window = MainWindow(client)
        if args.fake:
            window.setWindowTitle("x99oc (fake CPU)")
        window.show()
        return app.exec()


if __name__ == "__main__":
    sys.exit(main())
