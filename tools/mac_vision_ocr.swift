import CoreGraphics
import Foundation
import ImageIO
import Vision

struct OCRItem: Codable {
    let text: String
    let confidence: Double
    let x: Double
    let y: Double
    let w: Double
    let h: Double
    let cx: Double
    let cy: Double
}

private func round4(_ v: Double) -> Double {
    (v * 10000.0).rounded() / 10000.0
}

private func clamp01(_ v: Double) -> Double {
    max(0.0, min(1.0, v))
}

private func fail(_ msg: String, code: Int32 = 1) -> Never {
    FileHandle.standardError.write(Data((msg + "\n").utf8))
    exit(code)
}

var useFast = false
var langs: [String] = ["zh-Hans", "en-US"]
var imagePath: String? = nil

var idx = 1
let args = CommandLine.arguments
while idx < args.count {
    let a = args[idx]
    if a == "--fast" {
        useFast = true
    } else if a == "--langs", idx + 1 < args.count {
        idx += 1
        let parsed = args[idx]
            .split(separator: ",")
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty }
        if !parsed.isEmpty {
            langs = parsed
        }
    } else if a.hasPrefix("--") {
        // ignore unknown flags
    } else {
        imagePath = a
    }
    idx += 1
}

let imageData: Data
if let path = imagePath {
    do {
        imageData = try Data(contentsOf: URL(fileURLWithPath: path))
    } catch {
        fail("failed to read image file: \(error.localizedDescription)")
    }
} else {
    imageData = FileHandle.standardInput.readDataToEndOfFile()
}

guard !imageData.isEmpty else {
    fail("empty image input")
}

guard let src = CGImageSourceCreateWithData(imageData as CFData, nil),
      let cgImage = CGImageSourceCreateImageAtIndex(src, 0, nil) else {
    fail("failed to decode image data")
}

let request = VNRecognizeTextRequest()
request.recognitionLevel = useFast ? .fast : .accurate
request.usesLanguageCorrection = true
request.recognitionLanguages = langs
if #available(macOS 13.0, *) {
    request.automaticallyDetectsLanguage = true
}

let handler = VNImageRequestHandler(cgImage: cgImage, options: [:])
do {
    try handler.perform([request])
} catch {
    fail("vision ocr failed: \(error.localizedDescription)")
}

let observations = request.results ?? []
var items: [OCRItem] = []
items.reserveCapacity(observations.count)

for obs in observations {
    guard let top = obs.topCandidates(1).first else { continue }
    let text = top.string.trimmingCharacters(in: .whitespacesAndNewlines)
    if text.isEmpty { continue }
    let bb = obs.boundingBox
    let x = clamp01(Double(bb.origin.x))
    // Convert Vision bottom-left origin to top-left normalized screen coords.
    let y = clamp01(1.0 - Double(bb.origin.y) - Double(bb.size.height))
    let w = clamp01(Double(bb.size.width))
    let h = clamp01(Double(bb.size.height))
    let cx = clamp01(x + w / 2.0)
    let cy = clamp01(y + h / 2.0)
    items.append(OCRItem(
        text: text,
        confidence: round4(Double(top.confidence)),
        x: round4(x),
        y: round4(y),
        w: round4(w),
        h: round4(h),
        cx: round4(cx),
        cy: round4(cy)
    ))
}

// Sort into reading order: group rows by vertical center within 0.02, then left-to-right.
items.sort { a, b in
    if abs(a.cy - b.cy) <= 0.02 {
        return a.x < b.x
    }
    return a.cy < b.cy
}

let encoder = JSONEncoder()
encoder.outputFormatting = [.withoutEscapingSlashes]
do {
    let out = try encoder.encode(items)
    FileHandle.standardOutput.write(out)
    FileHandle.standardOutput.write(Data("\n".utf8))
} catch {
    fail("json encode failed: \(error.localizedDescription)")
}
