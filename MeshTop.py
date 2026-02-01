import sys
import json
import time
import folium
import io
import os
import csv
import meshtastic
import meshtastic.serial_interface
from pubsub import pub

from PySide6.QtWidgets import (QApplication, QMainWindow, QWidget, QVBoxLayout, 
                               QHBoxLayout, QTabWidget, QTableWidget, QTableWidgetItem, 
                               QPushButton, QTextEdit, QLabel, QGroupBox, QHeaderView, 
                               QSplitter, QLineEdit, QMessageBox, QComboBox, QCheckBox)
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtGui import QTextDocument
from PySide6.QtCore import Qt, QTimer, Signal, QObject

class MeshSignals(QObject):
    message_received = Signal(int, str, str, str) 

class MeshCommander(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Mesh Commander - Environmental Intel")
        self.setMinimumSize(1300, 900)
        
        self.interface = None
        self.active_channel = 0
        
        self.script_dir = os.path.dirname(os.path.abspath(__file__))
        self.log_folder = os.path.join(self.script_dir, "mesh_logs")
        
        self.unread_channels = set()
        self.last_known_coords = {} 
        
        if not os.path.exists(self.log_folder):
            os.makedirs(self.log_folder)

        self.signals = MeshSignals()
        self.signals.message_received.connect(self.process_received_message)

        self.channel_buffers = {i: QTextDocument() for i in range(8)}
        for i in range(8):
            self.ensure_csv_exists(i)
            self.load_channel_log(i)

        self.init_ui()
        pub.subscribe(self.on_receive_wrapper, "meshtastic.receive")
        
        self.sync_timer = QTimer()
        self.sync_timer.timeout.connect(self.sync_ui)
        self.sync_timer.start(10000)
        
        self.notify_timer = QTimer()
        self.notify_timer.timeout.connect(self.update_notifications)
        self.notify_timer.start(1000)

    def init_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)

        header = QHBoxLayout()
        self.lbl_status = QLabel("🔴 Status: Disconnected")
        self.lbl_status.setStyleSheet("font-weight: bold; color: red;")
        btn_conn = QPushButton("⚡ Connect USB Node")
        btn_conn.clicked.connect(self.connect_hardware)
        header.addWidget(self.lbl_status)
        header.addWidget(btn_conn)
        header.addStretch()
        layout.addLayout(header)

        main_splitter = QSplitter(Qt.Horizontal)

        left_panel = QWidget()
        left_lyt = QVBoxLayout(left_panel)
        
        filter_group = QGroupBox("Filters")
        filter_group.setMaximumHeight(80) 
        filter_lyt = QHBoxLayout()
        self.check_gps = QCheckBox("GPS Only")
        self.check_env = QCheckBox("Has Environmental Data")
        self.check_gps.stateChanged.connect(self.update_map)
        self.check_env.stateChanged.connect(self.update_map)
        filter_lyt.addWidget(self.check_gps)
        filter_lyt.addWidget(self.check_env)
        filter_group.setLayout(filter_lyt)
        
        left_lyt.addWidget(filter_group)
        self.map_browser = QWebEngineView()
        left_lyt.addWidget(self.map_browser)
        
        right_tabs = QTabWidget()
        chat_container = QWidget()
        chat_v_lyt = QVBoxLayout(chat_container)
        
        chan_ctrl = QHBoxLayout()
        self.chan_selector = QComboBox()
        self.chan_selector.currentIndexChanged.connect(self.switch_channel_view)
        chan_ctrl.addWidget(QLabel("<b>Channel:</b>"))
        chan_ctrl.addWidget(self.chan_selector)
        chat_v_lyt.addLayout(chan_ctrl)

        self.chat_display = QTextEdit()
        self.chat_display.setReadOnly(True)
        self.chat_display.setDocument(self.channel_buffers[0])
        self.chat_display.setStyleSheet("background-color: white; color: black;")
        
        self.chat_input = QLineEdit()
        self.chat_input.returnPressed.connect(self.send_broadcast)
        
        chat_v_lyt.addWidget(self.chat_display)
        chat_v_lyt.addWidget(self.chat_input)

        self.node_table = QTableWidget(0, 6)
        self.node_table.setHorizontalHeaderLabels(["ID", "User", "Batt", "SNR", "Temp", "Press"])
        self.node_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)

        right_tabs.addTab(chat_container, "💬 Chat")
        right_tabs.addTab(self.node_table, "📱 Inventory")

        main_splitter.addWidget(left_panel)
        main_splitter.addWidget(right_tabs)
        main_splitter.setStretchFactor(0, 3)
        main_splitter.setStretchFactor(1, 2)

        layout.addWidget(main_splitter)

    def ensure_csv_exists(self, index):
        csv_path = os.path.join(self.log_folder, f"channel{index}.csv")
        if not os.path.exists(csv_path) or os.stat(csv_path).st_size == 0:
            with open(csv_path, "w", encoding="utf-8", newline='') as f:
                writer = csv.writer(f)
                writer.writerow(["Timestamp", "Sender", "Message"])

    def update_notifications(self):
        current_idx = self.chan_selector.currentIndex()
        self.chan_selector.blockSignals(True)
        self.chan_selector.clear()
        for i in range(8):
            label = f"Channel {i}"
            if i in self.unread_channels and i != self.active_channel:
                label += " 🟡"
            self.chan_selector.addItem(label)
        self.chan_selector.setCurrentIndex(current_idx if current_idx >= 0 else 0)
        self.chan_selector.blockSignals(False)

    def update_map(self):
        if not self.interface: return
        current_coords = {}
        nodes_to_draw = []
        
        for nid, data in self.interface.nodes.items():
            pos = data.get('position', {})
            lat, lon = pos.get('latitude'), pos.get('longitude')
            metrics = data.get('deviceMetrics', {})
            env = data.get('environmentMetrics', {})
            
            if self.check_gps.isChecked() and (not lat or not lon): continue
            if self.check_env.isChecked() and not env: continue
            
            if lat and lon:
                current_coords[nid] = (lat, lon)
                nodes_to_draw.append((nid, lat, lon, metrics, env, data.get('user', {}).get('longName', str(nid))))

        if current_coords != self.last_known_coords:
            self.last_known_coords = current_coords
            m = folium.Map(location=[0, 0], zoom_start=2)
            locations = []
            
            for nid, lat, lon, metrics, env, name in nodes_to_draw:
                locations.append([lat, lon])
                temp = env.get('temperature', 'N/A')
                press = env.get('barometric_pressure', 'N/A')
                hum = env.get('relative_humidity', 'N/A')
                
                telemetry_html = f"""
                <div style='font-family: sans-serif; min-width: 150px;'>
                    <b>{name}</b><hr>
                    🔋 <b>Batt:</b> {metrics.get('batteryLevel', '?')}%<br>
                    🌡 <b>Temp:</b> {temp}°C<br>
                    ☁ <b>Press:</b> {press} hPa<br>
                    💧 <b>Hum:</b> {hum}%<br>
                    📡 <b>SNR:</b> {data.get('snr', 'N/A')}
                </div>
                """
                folium.Marker([lat, lon], popup=folium.Popup(telemetry_html, max_width=250), tooltip=name).add_to(m)

            if locations:
                m.fit_bounds(locations)
            self.map_browser.setHtml(m.get_root().render())

    def switch_channel_view(self, index):
        self.active_channel = index
        if index in self.unread_channels:
            self.unread_channels.remove(index)
        self.chat_display.setDocument(self.channel_buffers[index])
        self.chat_display.verticalScrollBar().setValue(self.chat_display.verticalScrollBar().maximum())

    def connect_hardware(self):
        try:
            if self.interface: self.interface.close()
            self.interface = meshtastic.serial_interface.SerialInterface()
            self.lbl_status.setText("🟢 Status: Connected")
            self.lbl_status.setStyleSheet("font-weight: bold; color: green;")
            self.update_map()
        except Exception as e:
            QMessageBox.critical(self, "Hardware Error", f"Connection failed: {e}")

    def on_receive_wrapper(self, packet, interface):
        """Called by Meshtastic thread. We redirect to Main Thread via Signals."""
        if 'decoded' in packet and packet['decoded']['portnum'] == 'TEXT_MESSAGE_APP':
            msg = packet['decoded']['payload'].decode('utf-8')
            sender = packet.get('fromId', 'Unknown')
            chan_idx = packet.get('channel', 0)
            time_str = time.strftime('%H:%M:%S', time.localtime())
            
            self.signals.message_received.emit(chan_idx, time_str, sender, msg)

    def process_received_message(self, chan_idx, time_str, sender, msg):
        """Runs in the Main Thread to safely update UI and Files."""
        if chan_idx != self.active_channel:
            self.unread_channels.add(chan_idx)

        formatted = f"<b>[{time_str}] {sender}:</b> {msg}<br>"
        
        cursor = self.channel_buffers[chan_idx].rootFrame().lastCursorPosition()
        cursor.movePosition(cursor.MoveOperation.End)
        cursor.insertHtml(formatted)
        
        self.write_to_log(chan_idx, formatted)
        self.write_to_csv(chan_idx, time_str, sender, msg)

    def send_broadcast(self):
        txt = self.chat_input.text()
        if self.interface and txt:
            try:
                self.interface.sendText(txt, channelIndex=self.active_channel)
                time_str = time.strftime('%H:%M:%S', time.localtime())
                formatted = f"<b style='color:green;'>[{time_str}] Me:</b> {txt}<br>"
                
                cursor = self.channel_buffers[self.active_channel].rootFrame().lastCursorPosition()
                cursor.movePosition(cursor.MoveOperation.End)
                cursor.insertHtml(formatted)
                
                self.write_to_log(self.active_channel, formatted)
                self.write_to_csv(self.active_channel, time_str, "Me", txt)
                self.chat_input.clear()
            except Exception as e:
                self.chat_display.append(f"<i style='color:red;'>Send Error: {e}</i>")

    def load_channel_log(self, index):
        path = os.path.join(self.log_folder, f"channel_{index}.txt")
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                self.channel_buffers[index].setHtml(f.read().replace("\n", "<br>"))

    def write_to_log(self, index, text):
        path = os.path.join(self.log_folder, f"channel_{index}.txt")
        with open(path, "a", encoding="utf-8") as f: 
            f.write(text + "\n")

    def write_to_csv(self, index, timestamp, sender, message):
        csv_path = os.path.join(self.log_folder, f"channel{index}.csv")
        with open(csv_path, "a", encoding="utf-8", newline='') as f:
            writer = csv.writer(f)
            writer.writerow([timestamp, sender, message])

    def sync_ui(self):
        if not self.interface: return
        self.update_map()
        self.update_table()

    def update_table(self):
        nodes = self.interface.nodes
        self.node_table.setRowCount(len(nodes))
        for i, (nid, data) in enumerate(nodes.items()):
            u = data.get('user', {})
            m = data.get('deviceMetrics', {})
            e = data.get('environmentMetrics', {})
            self.node_table.setItem(i, 0, QTableWidgetItem(str(nid)))
            self.node_table.setItem(i, 1, QTableWidgetItem(u.get('longName', 'N/A')))
            self.node_table.setItem(i, 2, QTableWidgetItem(f"{m.get('batteryLevel', '?')}%"))
            self.node_table.setItem(i, 3, QTableWidgetItem(str(data.get('snr', 'N/A'))))
            self.node_table.setItem(i, 4, QTableWidgetItem(f"{e.get('temperature', 'N/A')}°C"))
            self.node_table.setItem(i, 5, QTableWidgetItem(f"{e.get('barometric_pressure', 'N/A')} hPa"))

if __name__ == "__main__":
    app = QApplication(sys.argv)
    win = MeshCommander()
    win.show()
    sys.exit(app.exec())
