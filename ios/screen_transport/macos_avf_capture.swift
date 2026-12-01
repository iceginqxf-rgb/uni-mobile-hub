import AVFoundation
import CoreMedia
import CoreMediaIO
import CoreVideo
import Darwin
import Foundation
import VideoToolbox

private enum MsgType: UInt8 {
    case config = 0x01
    case key = 0x02
    case delta = 0x03
    case keyReset = 0x04
    case error = 0xFF
}

private struct CliConfig {
    var deviceName: String = ""
    var deviceUid: String = ""
    var excludeNames: Set<String> = []
    var port: UInt16 = 0
    var token: String = ""
    var fps: Int = 60
    var bitrate: Int = 4_000_000
    var parentPid: pid_t = 0
    var checkAuth: Bool = false
}

private func parseArgs(_ args: [String]) -> CliConfig {
    var cfg = CliConfig()
    var i = 1
    while i < args.count {
        let key = args[i]
        let nextVal: String? = (i + 1 < args.count) ? args[i + 1] : nil
        switch key {
        case "--name":
            if let v = nextVal { cfg.deviceName = v; i += 1 }
        case "--uid":
            if let v = nextVal { cfg.deviceUid = v; i += 1 }
        case "--exclude-name":
            if let v = nextVal {
                let norm = v.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
                if !norm.isEmpty { cfg.excludeNames.insert(norm) }
                i += 1
            }
        case "--port":
            if let v = nextVal, let p = UInt16(v) { cfg.port = p; i += 1 }
        case "--token":
            if let v = nextVal { cfg.token = v; i += 1 }
        case "--fps":
            if let v = nextVal, let f = Int(v), f > 0 { cfg.fps = min(120, f); i += 1 }
        case "--bitrate":
            if let v = nextVal, let b = Int(v), b >= 200_000 { cfg.bitrate = b; i += 1 }
        case "--parent-pid":
            if let v = nextVal, let pid = Int32(v), pid > 0 { cfg.parentPid = pid; i += 1 }
        case "--check-auth":
            cfg.checkAuth = true
        default:
            break
        }
        i += 1
    }
    return cfg
}

private func requestCameraAccess() -> Bool {
    let sem = DispatchSemaphore(value: 0)
    var granted = false
    AVCaptureDevice.requestAccess(for: .video) { ok in
        granted = ok
        sem.signal()
    }
    sem.wait()
    return granted
}

private func enableCmioScreenCapture() {
    var prop = CMIOObjectPropertyAddress(
        mSelector: CMIOObjectPropertySelector(kCMIOHardwarePropertyAllowScreenCaptureDevices),
        mScope: CMIOObjectPropertyScope(kCMIOObjectPropertyScopeGlobal),
        mElement: CMIOObjectPropertyElement(kCMIOObjectPropertyElementMain)
    )
    var allow: UInt32 = 1
    CMIOObjectSetPropertyData(
        CMIOObjectID(kCMIOObjectSystemObject),
        &prop,
        0,
        nil,
        UInt32(MemoryLayout<UInt32>.size),
        &allow
    )
}

private func findMuxedDevice(
    uid: String,
    name: String,
    excludeNames: Set<String> = [],
    timeoutSeconds: Double = 4.0
) -> AVCaptureDevice? {
    let start = Date()
    let deadline = start.addingTimeInterval(timeoutSeconds)
    let trimmedName = name.trimmingCharacters(in: .whitespacesAndNewlines)
    let lowerName = trimmedName.lowercased()
    while true {
        let discovery = AVCaptureDevice.DiscoverySession(
            deviceTypes: [.external],
            mediaType: .muxed,
            position: .unspecified
        )
        let devices = discovery.devices
        if !uid.isEmpty, let match = devices.first(where: { $0.uniqueID == uid }) {
            return match
        }
        if !trimmedName.isEmpty {
            if let exact = devices.first(where: { $0.localizedName == trimmedName }) {
                return exact
            }
            if let ci = devices.first(where: {
                $0.localizedName.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() == lowerName
            }) {
                return ci
            }
        }
        // Fallback after initial 0.8s discovery settle when CoreMediaIO cached an old DeviceName:
        // if all sibling connected iOS names are excluded and exactly one unmatched device remains, pick it.
        if !excludeNames.isEmpty && Date().timeIntervalSince(start) >= 0.8 {
            let remaining = devices.filter { dev in
                let norm = dev.localizedName.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
                return !excludeNames.contains(norm)
            }
            if remaining.count == 1 {
                return remaining[0]
            }
        }
        if Date() >= deadline {
            return nil
        }
        RunLoop.current.run(until: Date().addingTimeInterval(0.2))
    }
}

private final class SocketTransport: @unchecked Sendable {
    private let fd: Int32
    private let writeLock = NSLock()
    private var closed = false
    var onCommand: ((UInt8) -> Void)?
    var onDisconnect: (() -> Void)?

    init?(host: String, port: UInt16) {
        let s = Darwin.socket(AF_INET, SOCK_STREAM, 0)
        guard s >= 0 else { return nil }
        var noDelay: Int32 = 1
        setsockopt(s, IPPROTO_TCP, TCP_NODELAY, &noDelay, socklen_t(MemoryLayout<Int32>.size))

        var addr = sockaddr_in()
        addr.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
        addr.sin_family = sa_family_t(AF_INET)
        addr.sin_port = port.bigEndian
        addr.sin_addr.s_addr = inet_addr(host)

        let rc = withUnsafePointer(to: &addr) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                Darwin.connect(s, $0, socklen_t(MemoryLayout<sockaddr_in>.size))
            }
        }
        if rc != 0 {
            Darwin.close(s)
            return nil
        }
        self.fd = s
    }

    func sendRaw(_ data: Data) -> Bool {
        writeLock.lock()
        defer { writeLock.unlock() }
        if closed { return false }
        return data.withUnsafeBytes { rawBuf in
            guard let base = rawBuf.baseAddress else { return true }
            var sent = 0
            while sent < data.count {
                let n = Darwin.send(fd, base.advanced(by: sent), data.count - sent, 0)
                if n <= 0 {
                    if n < 0 && errno == EINTR { continue }
                    closed = true
                    return false
                }
                sent += n
            }
            return true
        }
    }

    func sendPacket(type: MsgType, payload: Data) -> Bool {
        var frame = Data(capacity: 5 + payload.count)
        frame.append(type.rawValue)
        var lenBE = UInt32(payload.count).bigEndian
        withUnsafeBytes(of: &lenBE) { frame.append(contentsOf: $0) }
        frame.append(payload)
        return sendRaw(frame)
    }

    func sendError(_ message: String) {
        _ = sendPacket(type: .error, payload: Data(message.utf8))
    }

    func startReading() {
        DispatchQueue.global(qos: .utility).async { [weak self] in
            guard let self = self else { return }
            var buf = [UInt8](repeating: 0, count: 64)
            while true {
                let n = Darwin.recv(self.fd, &buf, buf.count, 0)
                if n > 0 {
                    for i in 0..<n {
                        self.onCommand?(buf[i])
                    }
                } else if n < 0 && errno == EINTR {
                    continue
                } else {
                    break
                }
            }
            self.close()
            self.onDisconnect?()
        }
    }

    func close() {
        writeLock.lock()
        let already = closed
        closed = true
        writeLock.unlock()
        if !already {
            Darwin.shutdown(fd, SHUT_RDWR)
            Darwin.close(fd)
        }
    }
}

private final class CapturePipeline: NSObject, AVCaptureVideoDataOutputSampleBufferDelegate, @unchecked Sendable {
    private let transport: SocketTransport
    private let fps: Int
    private let bitrate: Int
    private let captureQueue = DispatchQueue(label: "com.unimobilehub.avf.capture", qos: .userInteractive)
    private let stateLock = NSLock()
    private var captureSession: AVCaptureSession?
    private var vtSession: VTCompressionSession?
    private var encWidth: Int = 0
    private var encHeight: Int = 0
    private var lastAvcC: Data = Data()
    private var needsReset: Bool = true
    private var forceNextKeyframe: Bool = true
    private var frameIndex: Int64 = 0
    private var stopped = false

    init(transport: SocketTransport, fps: Int, bitrate: Int) {
        self.transport = transport
        self.fps = fps
        self.bitrate = bitrate
        super.init()
    }

    func requestKeyframe() {
        stateLock.lock()
        forceNextKeyframe = true
        stateLock.unlock()
    }

    func start(device: AVCaptureDevice) throws {
        let session = AVCaptureSession()
        let input = try AVCaptureDeviceInput(device: device)
        guard session.canAddInput(input) else {
            throw NSError(domain: "UMHCapture", code: 1, userInfo: [NSLocalizedDescriptionKey: "Cannot add capture input"])
        }
        session.addInput(input)

        let output = AVCaptureVideoDataOutput()
        output.alwaysDiscardsLateVideoFrames = true
        output.videoSettings = [
            kCVPixelBufferPixelFormatTypeKey as String: Int(kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange)
        ]
        output.setSampleBufferDelegate(self, queue: captureQueue)
        guard session.canAddOutput(output) else {
            throw NSError(domain: "UMHCapture", code: 2, userInfo: [NSLocalizedDescriptionKey: "Cannot add capture output"])
        }
        session.addOutput(output)
        self.captureSession = session
        session.startRunning()
    }

    func stop() {
        stateLock.lock()
        if stopped {
            stateLock.unlock()
            return
        }
        stopped = true
        let vt = vtSession
        vtSession = nil
        let cs = captureSession
        captureSession = nil
        stateLock.unlock()

        cs?.stopRunning()
        if let vt = vt {
            VTCompressionSessionCompleteFrames(vt, untilPresentationTimeStamp: .invalid)
            VTCompressionSessionInvalidate(vt)
        }
    }

    private func ensureEncoder(width: Int, height: Int) -> VTCompressionSession? {
        if let existing = vtSession, encWidth == width, encHeight == height {
            return existing
        }
        if let old = vtSession {
            VTCompressionSessionCompleteFrames(old, untilPresentationTimeStamp: .invalid)
            VTCompressionSessionInvalidate(old)
            vtSession = nil
        }

        let callback: VTCompressionOutputCallback = { outputCallbackRefCon, _, status, _, sampleBuffer in
            guard status == noErr,
                  let refCon = outputCallbackRefCon,
                  let sb = sampleBuffer else { return }
            let pipeline = Unmanaged<CapturePipeline>.fromOpaque(refCon).takeUnretainedValue()
            pipeline.handleEncodedSample(sb)
        }

        var newSession: VTCompressionSession?
        let refCon = Unmanaged.passUnretained(self).toOpaque()
        let status = VTCompressionSessionCreate(
            allocator: kCFAllocatorDefault,
            width: Int32(width),
            height: Int32(height),
            codecType: kCMVideoCodecType_H264,
            encoderSpecification: nil,
            imageBufferAttributes: nil,
            compressedDataAllocator: nil,
            outputCallback: callback,
            refcon: refCon,
            compressionSessionOut: &newSession
        )
        guard status == noErr, let vt = newSession else {
            transport.sendError("VTCompressionSessionCreate failed (\(status))")
            return nil
        }

        VTSessionSetProperty(vt, key: kVTCompressionPropertyKey_RealTime, value: kCFBooleanTrue)
        VTSessionSetProperty(vt, key: kVTCompressionPropertyKey_AllowFrameReordering, value: kCFBooleanFalse)
        VTSessionSetProperty(vt, key: kVTCompressionPropertyKey_ProfileLevel, value: kVTProfileLevel_H264_High_AutoLevel)
        VTSessionSetProperty(vt, key: kVTCompressionPropertyKey_MaxKeyFrameInterval, value: NSNumber(value: fps * 2))
        VTSessionSetProperty(vt, key: kVTCompressionPropertyKey_MaxKeyFrameIntervalDuration, value: NSNumber(value: 2.0))
        VTSessionSetProperty(vt, key: kVTCompressionPropertyKey_ExpectedFrameRate, value: NSNumber(value: fps))
        VTSessionSetProperty(vt, key: kVTCompressionPropertyKey_AverageBitRate, value: NSNumber(value: bitrate))
        VTCompressionSessionPrepareToEncodeFrames(vt)

        vtSession = vt
        encWidth = width
        encHeight = height
        forceNextKeyframe = true
        needsReset = true
        return vt
    }

    func captureOutput(_ output: AVCaptureOutput, didOutput sampleBuffer: CMSampleBuffer, from connection: AVCaptureConnection) {
        guard let pixelBuffer = CMSampleBufferGetImageBuffer(sampleBuffer) else { return }
        let width = CVPixelBufferGetWidth(pixelBuffer)
        let height = CVPixelBufferGetHeight(pixelBuffer)
        guard width > 0, height > 0 else { return }

        stateLock.lock()
        if stopped {
            stateLock.unlock()
            return
        }
        guard let vt = ensureEncoder(width: width, height: height) else {
            stateLock.unlock()
            return
        }
        let wantKey = forceNextKeyframe
        forceNextKeyframe = false
        let pts = CMTime(value: frameIndex, timescale: CMTimeScale(max(1, fps)))
        frameIndex += 1
        stateLock.unlock()

        var frameProps: CFDictionary?
        if wantKey {
            frameProps = [kVTEncodeFrameOptionKey_ForceKeyFrame: kCFBooleanTrue] as CFDictionary
        }
        VTCompressionSessionEncodeFrame(
            vt,
            imageBuffer: pixelBuffer,
            presentationTimeStamp: pts,
            duration: CMTime(value: 1, timescale: CMTimeScale(max(1, fps))),
            frameProperties: frameProps,
            sourceFrameRefcon: nil,
            infoFlagsOut: nil
        )
    }

    private func handleEncodedSample(_ sampleBuffer: CMSampleBuffer) {
        var isKey = true
        if let attachments = CMSampleBufferGetSampleAttachmentsArray(sampleBuffer, createIfNecessary: false) as? [[CFString: Any]],
           let first = attachments.first,
           let notSync = first[kCMSampleAttachmentKey_NotSync] as? Bool,
           notSync {
            isKey = false
        }

        if let fmt = CMSampleBufferGetFormatDescription(sampleBuffer),
           let exts = CMFormatDescriptionGetExtensions(fmt) as? [CFString: Any],
           let atoms = exts[kCMFormatDescriptionExtension_SampleDescriptionExtensionAtoms] as? [String: Any],
           let avcC = atoms["avcC"] as? Data,
           avcC.count >= 4 {
            stateLock.lock()
            let changed = (avcC != lastAvcC)
            if changed {
                lastAvcC = avcC
                needsReset = true
            }
            stateLock.unlock()

            if changed {
                let codec = String(format: "avc1.%02x%02x%02x", avcC[1], avcC[2], avcC[3])
                let codecData = Data(codec.utf8)
                var cfgPayload = Data(capacity: 2 + codecData.count + avcC.count)
                var cLenBE = UInt16(codecData.count).bigEndian
                withUnsafeBytes(of: &cLenBE) { cfgPayload.append(contentsOf: $0) }
                cfgPayload.append(codecData)
                cfgPayload.append(avcC)
                if !transport.sendPacket(type: .config, payload: cfgPayload) {
                    stop()
                    exit(0)
                }
            }
        }

        guard let blockBuffer = CMSampleBufferGetDataBuffer(sampleBuffer) else { return }
        let totalLen = CMBlockBufferGetDataLength(blockBuffer)
        guard totalLen > 0 else { return }
        var payload = Data(count: totalLen)
        let copyStatus = payload.withUnsafeMutableBytes { rawBuf -> OSStatus in
            guard let base = rawBuf.baseAddress else { return -1 }
            return CMBlockBufferCopyDataBytes(blockBuffer, atOffset: 0, dataLength: totalLen, destination: base)
        }
        guard copyStatus == kCMBlockBufferNoErr else { return }

        let msgType: MsgType
        if isKey {
            stateLock.lock()
            let reset = needsReset
            if reset { needsReset = false }
            stateLock.unlock()
            msgType = reset ? .keyReset : .key
        } else {
            msgType = .delta
        }

        if !transport.sendPacket(type: msgType, payload: payload) {
            stop()
            exit(0)
        }
    }
}

@main
struct Main {
    static func main() {
        signal(SIGPIPE, SIG_IGN)
        let cfg = parseArgs(CommandLine.arguments)

        if cfg.checkAuth {
            let ok = requestCameraAccess()
            print(ok ? "GRANTED" : "DENIED")
            exit(ok ? 0 : 2)
        }

        guard cfg.port > 0, !cfg.token.isEmpty, (!cfg.deviceName.isEmpty || !cfg.deviceUid.isEmpty) else {
            fputs("Usage: UMHCapture --name <name> --port <port> --token <token> [--fps 60] [--bitrate 4000000]\n", stderr)
            exit(64)
        }

        guard let transport = SocketTransport(host: "127.0.0.1", port: cfg.port) else {
            fputs("Failed to connect to 127.0.0.1:\(cfg.port)\n", stderr)
            exit(1)
        }
        guard transport.sendRaw(Data((cfg.token + "\n").utf8)) else {
            exit(1)
        }

        if cfg.parentPid > 0 {
            let ppid = cfg.parentPid
            DispatchQueue.global(qos: .utility).async {
                while true {
                    Thread.sleep(forTimeInterval: 1.0)
                    if kill(ppid, 0) != 0 && errno == ESRCH {
                        transport.close()
                        exit(0)
                    }
                }
            }
        }

        guard requestCameraAccess() else {
            transport.sendError("macOS Camera permission denied for UMHCapture")
            transport.close()
            exit(2)
        }

        enableCmioScreenCapture()
        guard let device = findMuxedDevice(
            uid: cfg.deviceUid,
            name: cfg.deviceName,
            excludeNames: cfg.excludeNames
        ) else {
            transport.sendError("AVFoundation device not found: \(cfg.deviceName)")
            transport.close()
            exit(3)
        }

        let pipeline = CapturePipeline(transport: transport, fps: cfg.fps, bitrate: cfg.bitrate)
        transport.onCommand = { byte in
            if byte == 0x4B {
                pipeline.requestKeyframe()
            }
        }
        transport.onDisconnect = {
            pipeline.stop()
            exit(0)
        }
        transport.startReading()

        do {
            try pipeline.start(device: device)
        } catch {
            transport.sendError("Capture start failed: \(error.localizedDescription)")
            pipeline.stop()
            transport.close()
            exit(4)
        }

        RunLoop.main.run()
    }
}
