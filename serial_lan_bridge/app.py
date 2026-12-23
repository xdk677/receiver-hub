"""Desktop application and command-line entry point for Serial LAN Bridge."""

from __future__ import annotations

import argparse
import sys
import uuid
from datetime import datetime
from pathlib import Path

from .config import ConfigStore
from .headless import run_headless
from .models import (
    DEFAULT_BAUD_RATES,
    DEVICE_KIND_SERIAL,
    DEVICE_KIND_TCP,
    DeviceProfile,
)
from .network import accessible_endpoints, bind_host_choices
from .runtime_logging import RuntimeFileLogger, log_path_for_config
from .service import BridgeSnapshot, DeviceBridge
from .tcp_relay import TcpRelayBridge

try:
    from PyQt5.QtWidgets import (
        QCheckBox,
        QComboBox,
        QDialog,
        QDialogButtonBox,
        QFormLayout,
        QLabel,
        QLineEdit,
        QMainWindow,
        QMessageBox,
        QSpinBox,
        QTableWidgetItem,
        QVBoxLayout,
    )
except ModuleNotFoundError:
    QDialog = object  # type: ignore[assignment,misc]
    QMainWindow = object  # type: ignore[assignment,misc]


APP_TITLE = "串口 / 网口网桥  Serial LAN Bridge"
STATUS_TEXT = {
    "stopped": "已停止",
    "starting": "正在连接",
    "waiting": "等待连接",
    "online": "在线透传",
    "scanning": "自适应波特率",
    "querying": "正在查询设备",
    "serial_error": "串口离线",
    "tcp_error": "TCP 端口占用",
    "error": "运行异常",
}
STATUS_COLOR = {
    "stopped": "#64748B",
    "starting": "#2563EB",
    "waiting": "#B45309",
    "online": "#15803D",
    "scanning": "#7C3AED",
    "querying": "#0369A1",
    "serial_error": "#B91C1C",
    "tcp_error": "#B91C1C",
    "error": "#B91C1C",
}


def example_profile() -> DeviceProfile:
    """A safe, disabled example matching the common COM12 mapping."""
    return DeviceProfile(
        id="example-com12-4200",
        name="COM12 921600 → 4200",
        serial_port="COM12",
        baudrate=921600,
        bind_host="0.0.0.0",
        tcp_port=4200,
        enabled=False,
        auto_baud=True,
        auto_query=True,
        baud_candidates=DEFAULT_BAUD_RATES,
    )


def example_tcp_profile() -> DeviceProfile:
    """A safe, disabled example relaying a device Ethernet socket to the LAN."""
    return DeviceProfile(
        id="example-tcp-1111",
        name="192.0.2.151:1111 → 本机:1111",
        serial_port="",
        baudrate=0,
        kind=DEVICE_KIND_TCP,
        remote_host="192.0.2.151",
        remote_port=1111,
        bind_host="0.0.0.0",
        tcp_port=1111,
        enabled=False,
        auto_baud=False,
        auto_query=False,
        baud_candidates=(),
    )


def _run_gui(
    config_path: str | Path | None,
    *,
    autostart: bool,
    qt_args: list[str],
) -> int:
    try:
        from PyQt5 import QtCore, QtGui, QtWidgets
    except ModuleNotFoundError as error:
        print(
            f"缺少运行依赖 {error.name}，请执行: python -m pip install PyQt5 pyserial",
            file=sys.stderr,
        )
        return 2

    QtWidgets.QApplication.setAttribute(QtCore.Qt.AA_EnableHighDpiScaling, True)
    QtWidgets.QApplication.setAttribute(QtCore.Qt.AA_UseHighDpiPixmaps, True)
    application = QtWidgets.QApplication([sys.argv[0], *qt_args])
    application.setApplicationName("SerialLanBridge")
    application.setApplicationVersion("1.2.0")
    application.setOrganizationName("ByNav")
    application.setWindowIcon(_application_icon())
    application.setStyle("Fusion")
    font = QtGui.QFont("Microsoft YaHei UI", 9)
    application.setFont(font)
    application.setStyleSheet(_stylesheet())

    store = ConfigStore(config_path)
    config_existed = store.path.exists()
    try:
        profiles = store.load()
        if not config_existed:
            profiles = [example_profile(), example_tcp_profile()]
            store.save(profiles)
    except ValueError as error:
        QtWidgets.QMessageBox.critical(None, APP_TITLE, str(error))
        return 2

    window = MainWindow(store, profiles, autostart=autostart)
    window.show()
    return int(application.exec_())


def _application_icon():
    """Draw a compact bridge icon so the app and taskbar need no external assets."""
    from PyQt5.QtCore import QPointF, Qt
    from PyQt5.QtGui import (
        QColor,
        QIcon,
        QLinearGradient,
        QPainter,
        QPen,
        QPixmap,
    )

    pixmap = QPixmap(64, 64)
    pixmap.fill(Qt.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.Antialiasing, True)
    painter.setPen(Qt.NoPen)
    gradient = QLinearGradient(0, 0, 64, 64)
    gradient.setColorAt(0.0, QColor("#0B3558"))
    gradient.setColorAt(1.0, QColor("#078C98"))
    painter.setBrush(gradient)
    painter.drawRoundedRect(3, 3, 58, 58, 14, 14)
    painter.setPen(QPen(QColor(111, 218, 226, 145), 1))
    painter.setBrush(Qt.NoBrush)
    painter.drawRoundedRect(5, 5, 54, 54, 12, 12)
    segments = (
        (QPointF(17, 24), QPointF(46, 24)),
        (QPointF(38, 16), QPointF(46, 24)),
        (QPointF(38, 32), QPointF(46, 24)),
        (QPointF(47, 41), QPointF(18, 41)),
        (QPointF(26, 33), QPointF(18, 41)),
        (QPointF(26, 49), QPointF(18, 41)),
    )
    painter.setPen(QPen(QColor(2, 18, 32, 105), 5, Qt.SolidLine, Qt.RoundCap))
    for start, end in segments:
        painter.drawLine(start + QPointF(2, 2), end + QPointF(2, 2))
    painter.setPen(QPen(QColor("#FFFFFF"), 5, Qt.SolidLine, Qt.RoundCap))
    for start, end in segments:
        painter.drawLine(start, end)
    painter.end()
    return QIcon(pixmap)


class BridgeSignals:
    """Placeholder to make the runtime imports local to the GUI path."""

    def __new__(cls):
        from PyQt5.QtCore import QObject, pyqtSignal

        class _BridgeSignals(QObject):
            state_changed = pyqtSignal(object)
            log_message = pyqtSignal(str, str)

        return _BridgeSignals()


class DeviceDialog(QDialog):
    def __init__(self, profile: DeviceProfile, parent=None):
        super().__init__(parent)
        from PyQt5.QtCore import Qt
        from serial.tools import list_ports

        self._original = profile
        self.setWindowTitle("编辑设备" if parent is not None else "新增设备")
        self.setMinimumWidth(620)

        layout = QVBoxLayout(self)
        intro = QLabel(
            "一个设备对应一条独立透传链路。支持串口设备，也支持把设备网口"
            " TCP Server 转接给局域网客户端；两种模式都只转发原始字节。"
        )
        intro.setWordWrap(True)
        intro.setObjectName("hintLabel")
        layout.addWidget(intro)

        form = QFormLayout()
        form.setHorizontalSpacing(16)
        form.setVerticalSpacing(11)
        self.mode_form = form

        self.kind_combo = QComboBox()
        self.kind_combo.addItem("串口设备 → 局域网 TCP Server", DEVICE_KIND_SERIAL)
        self.kind_combo.addItem("设备网口 TCP → 局域网 TCP Server", DEVICE_KIND_TCP)
        kind_index = self.kind_combo.findData(profile.kind)
        self.kind_combo.setCurrentIndex(max(0, kind_index))
        form.addRow("设备类型", self.kind_combo)

        self.name_edit = QLineEdit(profile.name)
        self.name_edit.setPlaceholderText("例如：主控 GNSS 或 设备网口")
        form.addRow("设备名称", self.name_edit)

        self.serial_combo = QComboBox()
        self.serial_combo.setEditable(True)
        try:
            ports = list(list_ports.comports())
        except Exception:
            ports = []
        for port in sorted(ports, key=lambda item: item.device):
            self.serial_combo.addItem(port.device)
            self.serial_combo.setItemData(
                self.serial_combo.count() - 1,
                port.description,
                Qt.ToolTipRole,
            )
        if profile.serial_port and self.serial_combo.findText(profile.serial_port) < 0:
            self.serial_combo.addItem(profile.serial_port)
        self.serial_combo.setCurrentText(profile.serial_port)
        self.serial_combo.setToolTip("可直接输入 COM12，或从当前识别到的串口中选择")
        self._serial_port_label = QLabel("串口")
        form.addRow(self._serial_port_label, self.serial_combo)

        self.baud_combo = QComboBox()
        self.baud_combo.setEditable(True)
        for baud in DEFAULT_BAUD_RATES:
            self.baud_combo.addItem(str(baud))
        self.baud_combo.setCurrentText(str(profile.baudrate if profile.baudrate > 0 else 921600))
        self._baud_label = QLabel("初始 / 当前波特率")
        form.addRow(self._baud_label, self.baud_combo)

        self.remote_host_edit = QLineEdit(profile.remote_host)
        self.remote_host_edit.setPlaceholderText("例如：192.0.2.151")
        self._remote_host_label = QLabel("上游设备网口地址")
        form.addRow(self._remote_host_label, self.remote_host_edit)

        self.remote_port_spin = QSpinBox()
        self.remote_port_spin.setRange(1, 65535)
        self.remote_port_spin.setValue(profile.remote_port if profile.remote_port > 0 else 1111)
        self._remote_port_label = QLabel("上游设备网口端口")
        form.addRow(self._remote_port_label, self.remote_port_spin)

        self.candidates_edit = QLineEdit(", ".join(str(baud) for baud in profile.baud_candidates))
        self.candidates_edit.setPlaceholderText("9600, 115200, 460800, 921600")
        self._candidates_label = QLabel("自动波特率候选")
        form.addRow(self._candidates_label, self.candidates_edit)

        self.bind_combo = QComboBox()
        self.bind_combo.setEditable(True)
        for address in bind_host_choices():
            self.bind_combo.addItem(address)
        self.bind_combo.setCurrentText(profile.bind_host)
        self.bind_combo.setToolTip("0.0.0.0 表示监听本机所有网卡；也可填写本机固定局域网 IP")
        form.addRow("TCP 监听地址", self.bind_combo)

        self.port_spin = QSpinBox()
        self.port_spin.setRange(1, 65535)
        self.port_spin.setValue(profile.tcp_port)
        form.addRow("TCP 端口", self.port_spin)

        self.enabled_check = QCheckBox("工具启动时自动启动此设备")
        self.enabled_check.setChecked(profile.enabled)
        self.auto_baud_check = QCheckBox("串口静默或失配时自动被动识别波特率")
        self.auto_baud_check.setChecked(profile.auto_baud)
        self.auto_query_check = QCheckBox(
            "启动时自动查询 LOG VERSION 与 SETBOARDINFO（无客户端接入阶段）"
        )
        self.auto_query_check.setChecked(profile.auto_query)
        self.enabled_label = QLabel("")
        self._auto_baud_label = QLabel("")
        self._auto_query_label = QLabel("")
        form.addRow(self._auto_baud_label, self.auto_baud_check)
        form.addRow(self._auto_query_label, self.auto_query_check)
        form.addRow(self.enabled_label, self.enabled_check)
        layout.addLayout(form)

        self.mode_note = QLabel()
        self.mode_note.setWordWrap(True)
        self.mode_note.setObjectName("hintLabel")
        layout.addWidget(self.mode_note)

        self._serial_widgets = (
            self._serial_port_label,
            self.serial_combo,
            self._baud_label,
            self.baud_combo,
            self._candidates_label,
            self.candidates_edit,
            self._auto_baud_label,
            self.auto_baud_check,
        )
        self._tcp_widgets = (
            self._remote_host_label,
            self.remote_host_edit,
            self._remote_port_label,
            self.remote_port_spin,
        )
        self.kind_combo.currentIndexChanged.connect(self._update_kind_fields)

        serial_note = (
            "自适应先被动识别 NMEA / RTCM / 常见二进制帧，不向透传链路添加探测字节。"
            "设备查询属于独立管理通道，仅在无 TCP 客户端时执行。"
        )
        tcp_note = (
            "工具主动连接上游设备网口，并把本地 TCP Server 收到的字节原样转发给上游；"
            "上游返回的数据原样广播给所有本地客户端。上游断开会自动重连，"
            "空闲时可查询版本和 SN。请仅为支持北云指令的设备勾选自动查询。"
        )
        self._mode_notes = {
            DEVICE_KIND_SERIAL: serial_note,
            DEVICE_KIND_TCP: tcp_note,
        }
        self._update_kind_fields()

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("保存")
        buttons.button(QDialogButtonBox.Cancel).setText("取消")
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _accept(self) -> None:
        from PyQt5.QtWidgets import QMessageBox

        try:
            profile = self.profile()
        except ValueError as error:
            QMessageBox.warning(self, "配置无效", str(error))
            return
        self._result_profile = profile
        self.accept()

    def _update_kind_fields(self) -> None:
        kind = self.kind_combo.currentData()
        is_serial = kind == DEVICE_KIND_SERIAL
        if not is_serial and self.sender() is self.kind_combo:
            self.auto_query_check.setChecked(False)
        for widget in self._serial_widgets:
            widget.setVisible(is_serial)
        for widget in self._tcp_widgets:
            widget.setVisible(not is_serial)
        self.mode_note.setText(self._mode_notes[kind])
        self.adjustSize()

    def profile(self) -> DeviceProfile:
        kind = self.kind_combo.currentData()
        try:
            baudrate = int(self.baud_combo.currentText().strip())
            candidates = tuple(
                dict.fromkeys(
                    int(item.strip())
                    for item in self.candidates_edit.text().replace("，", ",").split(",")
                    if item.strip()
                )
            )
        except ValueError as error:
            raise ValueError("波特率和候选波特率必须是整数") from error
        if kind == DEVICE_KIND_TCP and baudrate <= 0:
            baudrate = 0
        profile = DeviceProfile(
            id=self._original.id,
            name=self.name_edit.text().strip(),
            serial_port=self.serial_combo.currentText().strip(),
            baudrate=baudrate,
            kind=kind,
            remote_host=self.remote_host_edit.text().strip(),
            remote_port=self.remote_port_spin.value(),
            bind_host=self.bind_combo.currentText().strip(),
            tcp_port=self.port_spin.value(),
            enabled=self.enabled_check.isChecked(),
            auto_baud=self.auto_baud_check.isChecked(),
            auto_query=self.auto_query_check.isChecked(),
            baud_candidates=candidates,
        )
        profile.validate()
        return profile


class MainWindow(QMainWindow):
    station_sync = None
    hub_update = None
    hub_payload = None

    def __init__(self, store: ConfigStore, profiles: list[DeviceProfile], *, autostart: bool):
        super().__init__()
        from PyQt5.QtCore import QTimer

        self.store = store
        if self.station_sync is not None:
            from PyQt5.QtWidgets import QLabel

            self.station_label = QLabel(self.station_sync.status)
            self.statusBar().addPermanentWidget(self.station_label)
            self.station_timer = QTimer(self)
            self.station_timer.timeout.connect(
                lambda: self.station_label.setText(self.station_sync.status)
            )
            self.station_timer.start(1500)
        self.profiles = list(profiles)
        self.bridges: dict[str, DeviceBridge | TcpRelayBridge] = {}
        self.live_snapshots: dict[str, BridgeSnapshot] = {}
        self.file_logger: RuntimeFileLogger | None
        try:
            self.file_logger = RuntimeFileLogger(log_path_for_config(store.path))
        except OSError:
            self.file_logger = None
        self.signals = BridgeSignals()
        self.signals.state_changed.connect(self._on_state_changed)
        self.signals.log_message.connect(self._append_log)

        self.setWindowTitle(APP_TITLE)
        self.setWindowIcon(_application_icon())
        self.resize(1380, 820)
        self.setMinimumSize(1040, 650)
        self._build_menu()
        self._build_ui()
        self._refresh_table()
        self._update_controls()
        self._update_summary()

        self.poll_timer = QTimer(self)
        self.poll_timer.timeout.connect(self._refresh_dynamic_values)
        self.poll_timer.start(500)
        if autostart:
            QTimer.singleShot(0, self._start_enabled_profiles)
        self._append_log(
            "INFO",
            f"配置文件: {self.store.path}；透传模式不修改、不封装任何字节",
        )
        if self.file_logger is None:
            self._append_log(
                "WARNING",
                f"无法创建滚动日志文件: {log_path_for_config(self.store.path)}",
            )

    def _build_menu(self) -> None:
        from PyQt5.QtWidgets import QAction

        file_menu = self.menuBar().addMenu("文件")
        open_config_action = QAction("打开配置目录", self)
        open_config_action.triggered.connect(lambda: self._open_directory(self.store.path.parent))
        file_menu.addAction(open_config_action)
        open_log_action = QAction("打开日志目录", self)
        open_log_action.triggered.connect(
            lambda: self._open_directory(log_path_for_config(self.store.path).parent)
        )
        file_menu.addAction(open_log_action)
        file_menu.addSeparator()
        exit_action = QAction("退出", self)
        exit_action.setShortcut("Ctrl+Q")
        exit_action.triggered.connect(self.close)
        file_menu.addAction(exit_action)

        device_menu = self.menuBar().addMenu("设备")
        add_action = QAction("新增设备", self)
        add_action.setShortcut("Ctrl+N")
        add_action.triggered.connect(self._add_device)
        device_menu.addAction(add_action)
        start_all_action = QAction("全部启动", self)
        start_all_action.triggered.connect(self._start_all)
        device_menu.addAction(start_all_action)
        stop_all_action = QAction("全部停止", self)
        stop_all_action.triggered.connect(self._stop_all)
        device_menu.addAction(stop_all_action)
        export = QAction("导出选中通道的启动原始数据", self)
        export.triggered.connect(self._export_startup)
        device_menu.addAction(export)
        if self.hub_update is not None:
            import webbrowser

            dashboard = QAction("数字孪生看板", self)
            dashboard.triggered.connect(lambda: webbrowser.open(self.dashboard_url))
            self.menuBar().addAction(dashboard)

        help_menu = self.menuBar().addMenu("帮助")
        usage_action = QAction("使用说明", self)
        usage_action.triggered.connect(self._show_usage)
        help_menu.addAction(usage_action)
        about_action = QAction("关于", self)
        about_action.triggered.connect(
            lambda: QMessageBox.about(
                self,
                "关于串口网桥",
                "Serial LAN Bridge 1.2.0\n\n"
                "串口到局域网、设备网口到局域网的 TCP 双向透明透传，"
                "支持设备管理、版本与板卡查询、波特率自适应和长时间运行保护。",
            )
        )
        help_menu.addAction(about_action)

    def _build_ui(self) -> None:
        from PyQt5.QtCore import Qt
        from PyQt5.QtWidgets import (
            QAbstractItemView,
            QFrame,
            QHBoxLayout,
            QLabel,
            QPlainTextEdit,
            QPushButton,
            QSplitter,
            QTableWidget,
            QVBoxLayout,
            QWidget,
        )

        central = QWidget()
        central.setObjectName("appRoot")
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(12)

        hero = QFrame()
        hero.setObjectName("hero")
        hero_layout = QHBoxLayout(hero)
        hero_layout.setContentsMargins(18, 13, 18, 13)
        title = QLabel("串口 / 网口网桥")
        title.setObjectName("title")
        subtitle = QLabel(
            "把 COM 串口或设备网口映射为局域网 TCP Server，双向透明透传并管理设备状态"
        )
        subtitle.setObjectName("subtitle")
        self.summary_label = QLabel()
        self.summary_label.setObjectName("summaryLabel")
        hero_layout.addWidget(title)
        hero_layout.addSpacing(12)
        hero_layout.addWidget(subtitle, 1)
        hero_layout.addWidget(self.summary_label)
        root.addWidget(hero)

        toolbar = QHBoxLayout()
        toolbar.setSpacing(8)
        self.add_button = QPushButton("新增设备")
        self.edit_button = QPushButton("编辑")
        self.delete_button = QPushButton("删除")
        self.start_button = QPushButton("启动")
        self.stop_button = QPushButton("停止")
        self.restart_button = QPushButton("重启")
        self.version_button = QPushButton("查询版本")
        self.board_button = QPushButton("查询 SN / 板卡")
        self.query_all_button = QPushButton("查询全部")
        self.start_button.setObjectName("primaryButton")
        self.stop_button.setObjectName("dangerButton")
        for button in (
            self.version_button,
            self.board_button,
            self.query_all_button,
        ):
            button.setObjectName("queryButton")
        for button in (
            self.add_button,
            self.edit_button,
            self.delete_button,
        ):
            toolbar.addWidget(button)
        toolbar.addSpacing(10)
        for button in (
            self.start_button,
            self.stop_button,
            self.restart_button,
        ):
            toolbar.addWidget(button)
        toolbar.addStretch(1)
        for button in (
            self.version_button,
            self.board_button,
            self.query_all_button,
        ):
            toolbar.addWidget(button)
        root.addLayout(toolbar)

        self.add_button.clicked.connect(self._add_device)
        self.edit_button.clicked.connect(self._edit_device)
        self.delete_button.clicked.connect(self._delete_device)
        self.start_button.clicked.connect(self._start_selected)
        self.stop_button.clicked.connect(self._stop_selected)
        self.restart_button.clicked.connect(self._restart_selected)
        self.version_button.clicked.connect(lambda: self._query_selected("version"))
        self.board_button.clicked.connect(lambda: self._query_selected("board"))
        self.query_all_button.clicked.connect(lambda: self._query_selected("all"))

        splitter = QSplitter(Qt.Vertical)
        splitter.setChildrenCollapsible(False)

        table_panel = QFrame()
        table_panel.setObjectName("panel")
        table_layout = QVBoxLayout(table_panel)
        table_layout.setContentsMargins(0, 0, 0, 0)
        self.table = QTableWidget(0, 13)
        self.table.setHorizontalHeaderLabels(
            [
                "运行状态",
                "自动启动",
                "类型",
                "设备名称",
                "上游源",
                "参数",
                "本机 TCP 监听",
                "局域网访问地址",
                "客户端",
                "版本",
                "板卡",
                "SN / BatchNum",
                "FactoryType",
            ]
        )
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(False)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(40)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.itemSelectionChanged.connect(self._update_controls)
        self.table.itemDoubleClicked.connect(lambda _item: self._edit_device())
        self.table.setColumnWidth(0, 108)
        self.table.setColumnWidth(1, 68)
        self.table.setColumnWidth(2, 58)
        self.table.setColumnWidth(3, 170)
        self.table.setColumnWidth(4, 156)
        self.table.setColumnWidth(5, 86)
        self.table.setColumnWidth(6, 128)
        self.table.setColumnWidth(7, 205)
        self.table.setColumnWidth(8, 58)
        self.table.setColumnWidth(9, 125)
        self.table.setColumnWidth(10, 72)
        self.table.setColumnWidth(11, 115)
        table_layout.addWidget(self.table)
        splitter.addWidget(table_panel)

        log_panel = QFrame()
        log_panel.setObjectName("logPanel")
        log_layout = QVBoxLayout(log_panel)
        log_layout.setContentsMargins(10, 8, 10, 10)
        log_layout.setSpacing(7)
        log_header = QHBoxLayout()
        log_title = QLabel("运行日志")
        log_title.setObjectName("panelTitle")
        log_header.addWidget(log_title)
        log_file_hint = QLabel(f"文件: {log_path_for_config(self.store.path)}")
        log_file_hint.setObjectName("logFileHint")
        log_header.addWidget(log_file_hint, 1)
        self.log_auto_scroll = QCheckBox("自动滚动")
        self.log_auto_scroll.setChecked(True)
        self.clear_log_button = QPushButton("清空界面")
        self.open_log_button = QPushButton("打开日志目录")
        log_header.addWidget(self.log_auto_scroll)
        log_header.addWidget(self.clear_log_button)
        log_header.addWidget(self.open_log_button)
        log_layout.addLayout(log_header)
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.document().setMaximumBlockCount(2000)
        log_layout.addWidget(self.log_view)
        self.clear_log_button.clicked.connect(self._clear_ui_log)
        self.open_log_button.clicked.connect(
            lambda: self._open_directory(log_path_for_config(self.store.path).parent)
        )
        splitter.addWidget(log_panel)
        splitter.setStretchFactor(0, 4)
        splitter.setStretchFactor(1, 1)
        root.addWidget(splitter, 1)

        self.detail_label = QLabel("选择设备后可编辑或启动")
        self.detail_label.setObjectName("detailLabel")
        self.detail_label.setWordWrap(True)
        root.addWidget(self.detail_label)
        self.statusBar().showMessage(f"配置自动保存到 {self.store.path}", 8000)

    def _selected_profile(self) -> DeviceProfile | None:
        from PyQt5.QtCore import Qt

        rows = self.table.selectionModel().selectedRows()
        if not rows:
            return None
        row = rows[0].row()
        item = self.table.item(row, 3)
        device_id = item.data(Qt.UserRole) if item is not None else None
        return next(
            (profile for profile in self.profiles if profile.id == device_id),
            None,
        )

    def _refresh_table(self) -> None:
        selected = self._selected_profile()
        selected_id = selected.id if selected else None
        self.table.setRowCount(len(self.profiles))
        for row, profile in enumerate(self.profiles):
            name_item = QTableWidgetItem()
            self.table.setItem(row, 3, name_item)
            self._fill_row(row, profile)
        if selected_id:
            for row, profile in enumerate(self.profiles):
                if profile.id == selected_id:
                    self.table.selectRow(row)
                    break
        self._update_controls()

    def _fill_row(self, row: int, profile: DeviceProfile) -> None:
        from PyQt5.QtCore import Qt
        from PyQt5.QtGui import QBrush, QColor
        from PyQt5.QtWidgets import QTableWidgetItem

        snapshot = self._snapshot_for(profile)
        status = snapshot.status
        is_serial = profile.kind == DEVICE_KIND_SERIAL
        upstream = (
            profile.serial_port if is_serial else f"{profile.remote_host}:{profile.remote_port}"
        )
        parameter = str(snapshot.baudrate) if is_serial else "TCP"
        endpoints = accessible_endpoints(profile, snapshot.tcp_port)
        values = [
            STATUS_TEXT.get(status, status),
            "是" if profile.enabled else "否",
            "串口" if is_serial else "网口",
            profile.name,
            upstream,
            parameter,
            f"{snapshot.bind_host}:{snapshot.tcp_port}",
            _compact_endpoint_text(endpoints),
            str(snapshot.client_count),
            snapshot.version or "—",
            snapshot.board_hw_type or "—",
            snapshot.batch_num or "—",
            snapshot.factory_type or "—",
        ]
        for column, text in enumerate(values):
            item = self.table.item(row, column)
            if item is None:
                item = QTableWidgetItem()
                self.table.setItem(row, column, item)
            item.setText(text)
            if column == 0:
                item.setForeground(QBrush(QColor(STATUS_COLOR.get(status, "#334155"))))
            if column == 3:
                item.setData(Qt.UserRole, profile.id)
                item.setToolTip(self._snapshot_detail(profile))
            elif column in {7, 9, 11}:
                if column == 7:
                    item.setToolTip(endpoints)
                else:
                    item.setToolTip(text)

    def _snapshot_for(self, profile: DeviceProfile) -> BridgeSnapshot:
        bridge = self.bridges.get(profile.id)
        if bridge is not None:
            snapshot = bridge.snapshot()
            self.live_snapshots[profile.id] = snapshot
            return snapshot
        snapshot = self.live_snapshots.get(profile.id)
        if snapshot is not None:
            return snapshot
        return BridgeSnapshot(
            profile_id=profile.id,
            status="stopped",
            detail="未启动",
            baudrate=profile.baudrate,
            bind_host=profile.bind_host,
            tcp_port=profile.tcp_port,
            client_count=0,
            version=None,
            board_hw_type=None,
            batch_num=None,
            factory_type=None,
            serial_to_tcp_bytes=0,
            tcp_to_serial_bytes=0,
            last_query_at=None,
            last_baud_change_at=None,
        )

    def _refresh_dynamic_values(self) -> None:
        for row, profile in enumerate(self.profiles):
            self._fill_row(row, profile)
        if self.hub_update is not None:
            self.hub_update(
                {
                    profile.tcp_port: (self._snapshot_for(profile), profile.id in self.bridges)
                    for profile in self.profiles
                }
            )
        self._update_detail()
        self._update_summary()

    def _update_summary(self) -> None:
        running = 0
        online = 0
        clients = 0
        transferred = 0
        for profile in self.profiles:
            snapshot = self._snapshot_for(profile)
            if profile.id in self.bridges:
                running += 1
            if snapshot.status == "online":
                online += 1
            clients += snapshot.client_count
            transferred += snapshot.serial_to_tcp_bytes + snapshot.tcp_to_serial_bytes
        self.summary_label.setText(
            f"运行 {running}/{len(self.profiles)}   "
            f"在线 {online}   TCP {clients}   透传 {_format_bytes(transferred)}"
        )

    def _update_controls(self) -> None:
        profile = self._selected_profile()
        has_selection = profile is not None
        running = bool(profile and profile.id in self.bridges)
        self.edit_button.setEnabled(has_selection)
        self.delete_button.setEnabled(has_selection)
        self.start_button.setEnabled(has_selection and not running)
        self.stop_button.setEnabled(has_selection and running)
        self.restart_button.setEnabled(has_selection and running)
        for button in (
            self.version_button,
            self.board_button,
            self.query_all_button,
        ):
            button.setEnabled(running)
        self._update_detail()

    def _update_detail(self) -> None:
        profile = self._selected_profile()
        if profile is None:
            self.detail_label.setText("选择设备后可编辑、启动或查询设备信息")
            return
        snapshot = self._snapshot_for(profile)
        left_label = "串口→TCP" if profile.kind == DEVICE_KIND_SERIAL else "上游→局域网"
        right_label = "TCP→串口" if profile.kind == DEVICE_KIND_SERIAL else "局域网→上游"
        self.detail_label.setText(
            f"{profile.name}：{self._snapshot_detail(profile)}  "
            f"{left_label} {snapshot.serial_to_tcp_bytes:,} B，"
            f"{right_label} {snapshot.tcp_to_serial_bytes:,} B"
        )

    def _snapshot_detail(self, profile: DeviceProfile) -> str:
        snapshot = self._snapshot_for(profile)
        detail = f"{STATUS_TEXT.get(snapshot.status, snapshot.status)} · {snapshot.detail}"
        if snapshot.last_query_at:
            timestamp = datetime.fromtimestamp(snapshot.last_query_at).strftime("%H:%M:%S")
            detail += f" · 最近查询 {timestamp}"
        return detail

    def _on_state_changed(self, snapshot: BridgeSnapshot) -> None:
        self.live_snapshots[snapshot.profile_id] = snapshot
        for row, profile in enumerate(self.profiles):
            if profile.id == snapshot.profile_id:
                self._fill_row(row, profile)
                break
        self._update_detail()
        self._update_summary()

    def _append_log(self, level: str, message: str) -> None:
        timestamp = datetime.now().strftime("%H:%M:%S")
        line = f"{timestamp}  {level:<7}  {message}"
        if self.file_logger is not None:
            self.file_logger.write(level, message)
        scroll_bar = self.log_view.verticalScrollBar()
        previous = scroll_bar.value()
        self.log_view.appendPlainText(line)
        if self.log_auto_scroll.isChecked():
            scroll_bar.setValue(scroll_bar.maximum())
        else:
            scroll_bar.setValue(previous)

    def _clear_ui_log(self) -> None:
        self.log_view.clear()

    def _new_profile(self) -> DeviceProfile:
        used_ports = {profile.tcp_port for profile in self.profiles}
        tcp_port = next(
            (candidate for candidate in range(4200, 65536) if candidate not in used_ports),
            4200,
        )
        return DeviceProfile(
            id=uuid.uuid4().hex,
            name=f"新设备 {len(self.profiles) + 1}",
            serial_port="",
            baudrate=921600,
            bind_host="0.0.0.0",
            tcp_port=tcp_port,
            enabled=False,
            auto_baud=True,
            auto_query=True,
            baud_candidates=DEFAULT_BAUD_RATES,
        )

    def _add_device(self) -> None:
        dialog = DeviceDialog(self._new_profile(), self)
        dialog.setWindowTitle("新增设备")
        if not dialog.exec_():
            return
        profile = dialog._result_profile
        profiles = [*self.profiles, profile]
        if self._save_profiles(profiles):
            self.profiles = profiles
            self._refresh_table()
            self.table.selectRow(len(self.profiles) - 1)
            self._append_log("INFO", f"已新增设备“{profile.name}”")

    def _edit_device(self) -> None:
        current = self._selected_profile()
        if current is None:
            return
        dialog = DeviceDialog(current, self)
        if not dialog.exec_():
            return
        updated = dialog._result_profile
        profiles = [updated if profile.id == current.id else profile for profile in self.profiles]
        if not self._save_profiles(profiles):
            return
        was_running = current.id in self.bridges
        if was_running:
            self._stop_profile(current.id, quiet=True)
        self.profiles = profiles
        self._refresh_table()
        if was_running:
            self._start_profile(updated.id)
        self._append_log("INFO", f"已更新设备“{updated.name}”")

    def _delete_device(self) -> None:
        current = self._selected_profile()
        if current is None:
            return
        answer = QMessageBox.question(
            self,
            "删除设备",
            f"确定删除“{current.name}”吗？",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return
        profiles = [profile for profile in self.profiles if profile.id != current.id]
        if not self._save_profiles(profiles):
            return
        if current.id in self.bridges:
            self._stop_profile(current.id)
        self.profiles = profiles
        self.live_snapshots.pop(current.id, None)
        self._refresh_table()
        self._append_log("INFO", f"已删除设备“{current.name}”")

    def _save_profiles(self, profiles: list[DeviceProfile]) -> bool:
        try:
            self.store.save(profiles)
            return True
        except (OSError, ValueError) as error:
            QMessageBox.critical(self, "保存失败", f"无法保存配置：{error}")
            return False

    def _open_directory(self, path: Path) -> None:
        from PyQt5.QtCore import QUrl
        from PyQt5.QtGui import QDesktopServices

        try:
            path.mkdir(parents=True, exist_ok=True)
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.resolve())))
        except OSError as error:
            QMessageBox.warning(self, "无法打开目录", str(error))

    def _show_usage(self) -> None:
        QMessageBox.information(
            self,
            "串口 / 网口网桥使用说明",
            "1. 串口设备：设置 COM 口和波特率，将串口映射为局域网 TCP Server。\n"
            "2. 网口设备：填写上游 IP:端口及本机监听端口，例如把 "
            "192.0.2.151:1111 转接到本机 1111。\n"
            "3. 点击“启动”后，从局域网连接列表中的 IP:端口访问。\n"
            "4. 两种模式都只转发原始字节；慢客户端超限时只断开该客户端。\n"
            "5. 串口和网口的版本与 SN 查询在存在客户端时排队执行。\n"
            "6. 仅记录启动停止、异常、重连、切换、查询和配置变更等关键日志；"
            "单个文件 1 MB，共保留 3 个历史文件，不记录透传数据内容。",
        )

    def _start_enabled_profiles(self) -> None:
        for profile in self.profiles:
            if profile.enabled and profile.id not in self.bridges:
                self._start_profile(profile.id)

    def _start_all(self) -> None:
        for profile in self.profiles:
            if profile.id not in self.bridges:
                self._start_profile(profile.id)

    def _stop_all(self) -> None:
        for profile in reversed(self.profiles):
            self._stop_profile(profile.id, quiet=True)

    def _create_bridge(self, profile: DeviceProfile) -> DeviceBridge | TcpRelayBridge:
        signals = self.signals
        device_name = profile.name

        def on_log(level: str, message: str) -> None:
            signals.log_message.emit(level, f"[{device_name}] {message}")

        bridge_class = DeviceBridge if profile.kind == DEVICE_KIND_SERIAL else TcpRelayBridge
        bridge = bridge_class(
            profile,
            on_state=signals.state_changed.emit,
            on_log=on_log,
        )
        bridge.on_payload = self.hub_payload
        return bridge

    def _start_profile(self, device_id: str) -> None:
        profile = next((item for item in self.profiles if item.id == device_id), None)
        if profile is None or device_id in self.bridges:
            return
        bridge = self._create_bridge(profile)
        self.bridges[device_id] = bridge
        try:
            bridge.start()
        except Exception as error:
            self.bridges.pop(device_id, None)
            QMessageBox.critical(self, "启动失败", str(error))
            return
        self.live_snapshots[device_id] = bridge.snapshot()
        self._update_controls()
        self._update_summary()

    def _stop_profile(self, device_id: str, *, quiet: bool = False) -> None:
        bridge = self.bridges.pop(device_id, None)
        if bridge is None:
            return
        try:
            bridge.stop()
        except Exception as error:
            self.bridges[device_id] = bridge
            if not quiet:
                QMessageBox.warning(self, "停止失败", str(error))
            return
        self.live_snapshots[device_id] = bridge.snapshot()
        self._update_controls()
        self._update_summary()

    def _export_startup(self) -> None:
        from PyQt5.QtWidgets import QFileDialog

        profile = self._selected_profile()
        bridge = self.bridges.get(profile.id) if profile else None
        raw = bridge.startup.sample() if bridge else b""
        if not raw:
            QMessageBox.information(self, "启动数据", "请选中已运行并收到数据的通道。")
            return
        target, _ = QFileDialog.getSaveFileName(
            self,
            "启动原始数据 · 从首字节起最多 15 秒或 2 MiB",
            f"startup-{profile.tcp_port}.dat",
            "原始数据 (*.dat)",
        )
        if target:
            try:
                Path(target).write_bytes(raw)
            except OSError as error:
                QMessageBox.critical(self, "保存失败", str(error))

    def _start_selected(self) -> None:
        profile = self._selected_profile()
        if profile is not None:
            self._start_profile(profile.id)

    def _stop_selected(self) -> None:
        profile = self._selected_profile()
        if profile is not None:
            self._stop_profile(profile.id)

    def _restart_selected(self) -> None:
        profile = self._selected_profile()
        if profile is None:
            return
        self._stop_profile(profile.id)
        if profile.id not in self.bridges:
            self._start_profile(profile.id)

    def _query_selected(self, kind: str) -> None:
        profile = self._selected_profile()
        if profile is None or profile.id not in self.bridges:
            return
        bridge = self.bridges[profile.id]
        bridge.request_query(kind)
        if bridge.snapshot().client_count:
            QMessageBox.information(
                self,
                "查询已排队",
                "当前已有透传客户端。为保证链路不混入管理命令和查询回包，"
                "查询将在所有客户端断开后自动执行。",
            )

    def closeEvent(self, event) -> None:
        for device_id in list(self.bridges):
            self._stop_profile(device_id, quiet=True)
        self._append_log("INFO", "串口 / 网口网桥已退出")
        if self.file_logger is not None:
            self.file_logger.close()
            self.file_logger = None
        event.accept()


def _format_bytes(value: int) -> str:
    size = float(value)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(size)} {unit}"
            return f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{value} B"


def _compact_endpoint_text(endpoints: str) -> str:
    values = endpoints.split()
    if len(values) <= 2:
        return "  ".join(values)
    return f"{values[0]}  {values[1]}  +{len(values) - 2}"


def _stylesheet() -> str:
    return """
    QMainWindow, QDialog { background: #F3F6FA; }
    QWidget#appRoot { background: #F3F6FA; }
    QWidget, QLabel { color: #172033; }
    QFrame#hero {
        background: #0F2A43;
        border-radius: 10px;
    }
    QFrame#hero QLabel { background: transparent; }
    QLabel#title { color: #FFFFFF; font-size: 22px; font-weight: 700; }
    QLabel#subtitle { color: #C7D7E6; font-size: 12px; }
    QLabel#summaryLabel {
        color: #E7F1F9;
        background: rgba(255, 255, 255, 24);
        border: 1px solid rgba(255, 255, 255, 45);
        border-radius: 7px;
        padding: 8px 12px;
        font-weight: 600;
    }
    QLabel#hintLabel { color: #526174; background: #EEF3F8; padding: 9px 11px; border-radius: 6px; }
    QLabel#detailLabel { color: #445268; padding: 5px 3px; }
    QFrame#panel { background: #FFFFFF; border: 1px solid #D9E1EA; border-radius: 8px; }
    QFrame#logPanel { background: #FFFFFF; border: 1px solid #D9E1EA; border-radius: 8px; }
    QLabel#panelTitle { color: #22354D; font-size: 13px; font-weight: 700; }
    QLabel#logFileHint { color: #7A8899; font-size: 11px; }
    QTableWidget {
        background: #FFFFFF;
        alternate-background-color: #F7F9FC;
        border: none;
        gridline-color: #E4EAF1;
        selection-background-color: #DDECF8;
        selection-color: #172033;
    }
    QHeaderView::section {
        background: #EAF0F6;
        color: #334155;
        border: none;
        border-bottom: 1px solid #CFD9E4;
        padding: 8px 7px;
        font-weight: 600;
    }
    QPushButton {
        background: #FFFFFF;
        border: 1px solid #C7D2DF;
        border-radius: 6px;
        padding: 7px 12px;
        color: #1E334D;
    }
    QPushButton:hover { background: #EAF3FB; border-color: #8AAECC; }
    QPushButton:pressed { background: #D8E8F5; }
    QPushButton:disabled { color: #9AA7B6; background: #EEF2F6; border-color: #DDE4EB; }
    QPushButton#primaryButton { background: #147D64; border-color: #147D64; color: #FFFFFF; font-weight: 600; }
    QPushButton#primaryButton:hover { background: #106B56; border-color: #106B56; }
    QPushButton#primaryButton:disabled { background: #DDE7E4; border-color: #DDE7E4; color: #98AAA4; }
    QPushButton#dangerButton { color: #A33A32; border-color: #D9B2AE; }
    QPushButton#dangerButton:hover { background: #FBEDEC; border-color: #C9837C; }
    QPushButton#queryButton { color: #1C5D8B; border-color: #B8D1E4; }
    QPushButton#queryButton:disabled { color: #9AA7B6; background: #EEF2F6; border-color: #DDE4EB; }
    QLineEdit, QComboBox, QSpinBox {
        background: #FFFFFF;
        border: 1px solid #C7D2DF;
        border-radius: 5px;
        padding: 6px 8px;
        min-height: 20px;
    }
    QLineEdit:focus, QComboBox:focus, QSpinBox:focus { border: 1px solid #367EBA; }
    QMenuBar { background: #F3F6FA; color: #334155; padding: 2px 4px; }
    QMenuBar::item:selected { background: #DCEAF5; border-radius: 4px; }
    QMenu { background: #FFFFFF; border: 1px solid #CFD9E4; padding: 4px; }
    QMenu::item { padding: 6px 22px 6px 10px; border-radius: 4px; }
    QMenu::item:selected { background: #E5F0F8; color: #153B5A; }
    QGroupBox {
        background: #FFFFFF;
        border: 1px solid #D9E1EA;
        border-radius: 8px;
        margin-top: 9px;
        padding-top: 9px;
        font-weight: 600;
    }
    QGroupBox::title { subcontrol-origin: margin; left: 12px; padding: 0 5px; }
    QPlainTextEdit {
        background: #101923;
        color: #D7E3EE;
        border: none;
        border-radius: 5px;
        font-family: Consolas, "Cascadia Mono", monospace;
        font-size: 12px;
        padding: 7px;
    }
    QStatusBar { background: #E8EEF5; color: #526174; }
    """


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="serial-lan-bridge",
        description="串口到局域网 TCP Server 的双向透明透传工具",
    )
    parser.add_argument("--config", help="设备配置 JSON 路径")
    parser.add_argument("--headless", action="store_true", help="不启动界面，只运行已配置设备")
    parser.add_argument(
        "--no-autostart",
        action="store_true",
        help="图形界面启动后不自动启动 enabled=true 的设备",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args, extra = parser.parse_known_args(argv)
    if args.headless:
        if extra:
            parser.error(f"无法识别的参数: {' '.join(extra)}")
        return run_headless(args.config)
    return _run_gui(
        args.config,
        autostart=not args.no_autostart,
        qt_args=extra,
    )


if __name__ == "__main__":
    raise SystemExit(main())
