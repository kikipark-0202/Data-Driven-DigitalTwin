import CoreBluetooth
import Foundation

struct ScanEvent: Encodable {
    let type: String
    var state: String? = nil
    var name: String? = nil
    var receivedAt: Int64? = nil
    var rssi: Int? = nil
    var connectable: Bool? = nil
}

final class AnchorScanner: NSObject, CBCentralManagerDelegate {
    private let anchors: Set<String> = (1...4).reduce(into: []) { names, id in
        names.insert(String(format: "DT_ANCHOR_%02d", id))
    }
    private let output: FileHandle
    private let encoder = JSONEncoder()

    init(output: FileHandle) {
        self.output = output
    }

    private func emit(_ event: ScanEvent) {
        do {
            var data = try encoder.encode(event)
            data.append(0x0a)
            try output.write(contentsOf: data)
        } catch {
            exit(1)
        }
    }

    func centralManagerDidUpdateState(_ central: CBCentralManager) {
        let state: String
        switch central.state {
        case .poweredOn: state = "scanning"
        case .poweredOff: state = "powered_off"
        case .unauthorized: state = "unauthorized"
        case .unsupported: state = "unsupported"
        case .resetting: state = "resetting"
        default: state = "starting"
        }
        emit(ScanEvent(type: "state", state: state))
        if central.state == .poweredOn {
            central.scanForPeripherals(withServices: nil, options: [CBCentralManagerScanOptionAllowDuplicatesKey: true])
        }
    }

    func centralManager(_ central: CBCentralManager, didDiscover peripheral: CBPeripheral, advertisementData: [String: Any], rssi: NSNumber) {
        guard let name = advertisementData[CBAdvertisementDataLocalNameKey] as? String,
              anchors.contains(name) else { return }
        let strength = rssi.intValue
        emit(ScanEvent(
            type: "advertisement",
            name: name,
            receivedAt: Int64(Date().timeIntervalSince1970 * 1000),
            rssi: strength == 127 ? nil : strength,
            connectable: (advertisementData[CBAdvertisementDataIsConnectable] as? NSNumber)?.boolValue
        ))
    }
}

let arguments = CommandLine.arguments
guard arguments.count == 3,
      let parent = Int32(arguments[2]),
      let output = try? FileHandle(forWritingTo: URL(fileURLWithPath: arguments[1])) else { exit(1) }
let scanner = AnchorScanner(output: output)
let manager = CBCentralManager(delegate: scanner, queue: .main)
while kill(parent, 0) == 0 && !FileManager.default.fileExists(atPath: arguments[1] + ".stop") {
    RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.25))
}
manager.stopScan()
