import AppKit
import CoreImage
import Foundation
import Vision

// TalkCut 自研 macOS Vision 人像抠图与人脸质量分析工具
// 用法: portrait_cutout <input_img> [--out cutout.png] [--analyze-only] [--pad 0.04] [--feather 1.2] [--no-crop]

struct CutoutOutput: Codable {
    var ok: Bool
    var cutout_path: String?
    var width: Int
    var height: Int
    var person_bbox_norm: [Double]?
    var face_bbox_norm: [Double]?
    var face_quality: Double?
    var ear_left: Double?
    var ear_right: Double?
    var ear_min: Double?
    var mar: Double?
    var is_blinking: Bool
    var is_mouth_wide: Bool
    var error: String?
}

func emitJSON(_ payload: CutoutOutput) -> Never {
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.sortedKeys]
    if let data = try? encoder.encode(payload), let text = String(data: data, encoding: .utf8) {
        print(text)
    } else {
        print("{\"ok\":false,\"error\":\"json_encode_failed\"}")
    }
    exit(payload.ok ? 0 : 1)
}

func aspectRatioOfRegion(_ region: VNFaceLandmarkRegion2D?) -> Double? {
    guard let region = region, region.pointCount >= 4 else { return nil }
    let pts = region.normalizedPoints
    var minX = Double.greatestFiniteMagnitude
    var maxX = -Double.greatestFiniteMagnitude
    var minY = Double.greatestFiniteMagnitude
    var maxY = -Double.greatestFiniteMagnitude
    for p in pts {
        let x = Double(p.x)
        let y = Double(p.y)
        if x < minX { minX = x }
        if x > maxX { maxX = x }
        if y < minY { minY = y }
        if y > maxY { maxY = y }
    }
    let width = maxX - minX
    let height = maxY - minY
    guard width > 1e-5 else { return nil }
    return height / width
}

func loadOrientedCIImage(url: URL) -> CIImage? {
    guard let img = CIImage(contentsOf: url) else { return nil }
    if let orientNum = img.properties[kCGImagePropertyOrientation as String] as? NSNumber {
        return img.oriented(forExifOrientation: orientNum.int32Value)
    }
    return img
}

func findAlphaBounds(cgImage: CGImage, threshold: UInt8 = 127) -> CGRect? {
    let width = cgImage.width
    let height = cgImage.height
    let bytesPerRow = width * 4
    var buffer = [UInt8](repeating: 0, count: bytesPerRow * height)
    guard let colorSpace = CGColorSpace(name: CGColorSpace.sRGB),
          let ctx = CGContext(
            data: &buffer,
            width: width,
            height: height,
            bitsPerComponent: 8,
            bytesPerRow: bytesPerRow,
            space: colorSpace,
            bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
          )
    else { return nil }

    ctx.draw(cgImage, in: CGRect(x: 0, y: 0, width: width, height: height))

    var minX = width
    var maxX = -1
    var minY = height
    var maxY = -1

    for y in 0..<height {
        let rowOffset = y * bytesPerRow
        for x in 0..<width {
            let alpha = buffer[rowOffset + x * 4 + 3]
            if alpha > threshold {
                if x < minX { minX = x }
                if x > maxX { maxX = x }
                if y < minY { minY = y }
                if y > maxY { maxY = y }
            }
        }
    }

    if maxX < minX || maxY < minY {
        return nil
    }
    // CoreImage 坐标系原点在左下，CGContext 扫描行 y=0 在顶部，转换为顶部原点像素框
    return CGRect(x: minX, y: minY, width: maxX - minX + 1, height: maxY - minY + 1)
}

func writePNG(cgImage: CGImage, to url: URL) -> Bool {
    let rep = NSBitmapImageRep(cgImage: cgImage)
    guard let data = rep.representation(using: .png, properties: [:]) else { return false }
    do {
        try FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
        try data.write(to: url, options: .atomic)
        return true
    } catch {
        return false
    }
}

// ============ CLI 参数解析 ============

let args = CommandLine.arguments
if args.count < 2 {
    emitJSON(CutoutOutput(
        ok: false, cutout_path: nil, width: 0, height: 0,
        person_bbox_norm: nil, face_bbox_norm: nil, face_quality: nil,
        ear_left: nil, ear_right: nil, ear_min: nil, mar: nil,
        is_blinking: false, is_mouth_wide: false,
        error: "missing_input_image"
    ))
}

let inputPath = args[1]
var outPath: String? = nil
var analyzeOnly = false
var padRatio: Double = 0.04
var featherSigma: Double = 1.2
var noCrop = false

var idx = 2
while idx < args.count {
    switch args[idx] {
    case "--out":
        if idx + 1 < args.count {
            outPath = args[idx + 1]
            idx += 2
        } else {
            idx += 1
        }
    case "--analyze-only":
        analyzeOnly = true
        idx += 1
    case "--pad":
        if idx + 1 < args.count, let v = Double(args[idx + 1]) {
            padRatio = max(0.0, min(0.25, v))
            idx += 2
        } else {
            idx += 1
        }
    case "--feather":
        if idx + 1 < args.count, let v = Double(args[idx + 1]) {
            featherSigma = max(0.0, min(8.0, v))
            idx += 2
        } else {
            idx += 1
        }
    case "--no-crop":
        noCrop = true
        idx += 1
    default:
        idx += 1
    }
}

let inputURL = URL(fileURLWithPath: inputPath)
guard let ciImage = loadOrientedCIImage(url: inputURL) else {
    emitJSON(CutoutOutput(
        ok: false, cutout_path: nil, width: 0, height: 0,
        person_bbox_norm: nil, face_bbox_norm: nil, face_quality: nil,
        ear_left: nil, ear_right: nil, ear_min: nil, mar: nil,
        is_blinking: false, is_mouth_wide: false,
        error: "failed_to_load_image"
    ))
}

let extent = ciImage.extent
let origW = Int(extent.width.rounded())
let origH = Int(extent.height.rounded())
let ciContext = CIContext(options: [.workingColorSpace: CGColorSpace(name: CGColorSpace.sRGB)!])

// ============ Vision 联合推理 ============

let faceQualityReq = VNDetectFaceCaptureQualityRequest()
let faceLandmarksReq = VNDetectFaceLandmarksRequest()
var requests: [VNRequest] = [faceQualityReq, faceLandmarksReq]

var personSegReq: VNGeneratePersonSegmentationRequest? = nil
if !analyzeOnly {
    let seg = VNGeneratePersonSegmentationRequest()
    seg.qualityLevel = .accurate
    seg.outputPixelFormat = kCVPixelFormatType_OneComponent8
    personSegReq = seg
    requests.append(seg)
}

let handler = VNImageRequestHandler(ciImage: ciImage, options: [:])
do {
    try handler.perform(requests)
} catch {
    emitJSON(CutoutOutput(
        ok: false, cutout_path: nil, width: origW, height: origH,
        person_bbox_norm: nil, face_bbox_norm: nil, face_quality: nil,
        ear_left: nil, ear_right: nil, ear_min: nil, mar: nil,
        is_blinking: false, is_mouth_wide: false,
        error: "vision_perform_failed:\(error.localizedDescription)"
    ))
}

// 解析主脸框 + 质量分
var faceBboxNorm: [Double]? = nil
var faceQuality: Double? = nil
if let qObs = faceQualityReq.results, !qObs.isEmpty {
    let bestFace = qObs.max(by: { ($0.boundingBox.width * $0.boundingBox.height) < ($1.boundingBox.width * $1.boundingBox.height) })!
    let bb = bestFace.boundingBox
    // Vision 原生 Y 轴自底向上 → 转为左上角原点归一化 [x, y, w, h]
    let yTop = 1.0 - Double(bb.origin.y) - Double(bb.height)
    faceBboxNorm = [
        max(0.0, min(1.0, Double(bb.origin.x))),
        max(0.0, min(1.0, yTop)),
        max(0.0, min(1.0, Double(bb.width))),
        max(0.0, min(1.0, Double(bb.height))),
    ]
    if let q = bestFace.faceCaptureQuality {
        faceQuality = Double(q)
    }
}

// 解析人眼 EAR 与嘴部 MAR
var earLeft: Double? = nil
var earRight: Double? = nil
var earMin: Double? = nil
var marVal: Double? = nil
var isBlinking = false
var isMouthWide = false

if let lObs = faceLandmarksReq.results, !lObs.isEmpty {
    let mainFace = lObs.max(by: { ($0.boundingBox.width * $0.boundingBox.height) < ($1.boundingBox.width * $1.boundingBox.height) })!
    if faceBboxNorm == nil {
        let bb = mainFace.boundingBox
        let yTop = 1.0 - Double(bb.origin.y) - Double(bb.height)
        faceBboxNorm = [Double(bb.origin.x), yTop, Double(bb.width), Double(bb.height)]
    }
    if let lm = mainFace.landmarks {
        earLeft = aspectRatioOfRegion(lm.leftEye)
        earRight = aspectRatioOfRegion(lm.rightEye)
        if let el = earLeft, let er = earRight {
            earMin = min(el, er)
        } else {
            earMin = earLeft ?? earRight
        }
        if let em = earMin, em < 0.17 {
            isBlinking = true
        }
        marVal = aspectRatioOfRegion(lm.innerLips) ?? aspectRatioOfRegion(lm.outerLips)
        if let m = marVal, m > 0.42 {
            isMouthWide = true
        }
    }
}

// 若仅做分析模式，直接输出 JSON
if analyzeOnly {
    emitJSON(CutoutOutput(
        ok: true, cutout_path: nil, width: origW, height: origH,
        person_bbox_norm: nil, face_bbox_norm: faceBboxNorm, face_quality: faceQuality,
        ear_left: earLeft, ear_right: earRight, ear_min: earMin, mar: marVal,
        is_blinking: isBlinking, is_mouth_wide: isMouthWide, error: nil
    ))
}

// ============ 人像分割透明 PNG 合成 ============

guard let segObs = personSegReq?.results?.first as? VNPixelBufferObservation else {
    emitJSON(CutoutOutput(
        ok: false, cutout_path: nil, width: origW, height: origH,
        person_bbox_norm: nil, face_bbox_norm: faceBboxNorm, face_quality: faceQuality,
        ear_left: earLeft, ear_right: earRight, ear_min: earMin, mar: marVal,
        is_blinking: isBlinking, is_mouth_wide: isMouthWide,
        error: "no_person_segmentation_result"
    ))
}

let maskPixelBuffer = segObs.pixelBuffer
var maskImage = CIImage(cvPixelBuffer: maskPixelBuffer)
let scaleX = extent.width / maskImage.extent.width
let scaleY = extent.height / maskImage.extent.height
maskImage = maskImage.transformed(by: CGAffineTransform(scaleX: scaleX, y: scaleY))
if featherSigma > 0.05 {
    maskImage = maskImage.clampedToExtent().applyingGaussianBlur(sigma: featherSigma).cropped(to: extent)
}

let transparentBg = CIImage(color: CIColor(red: 0, green: 0, blue: 0, alpha: 0)).cropped(to: extent)
guard let blendFilter = CIFilter(name: "CIBlendWithMask") else {
    emitJSON(CutoutOutput(
        ok: false, cutout_path: nil, width: origW, height: origH,
        person_bbox_norm: nil, face_bbox_norm: faceBboxNorm, face_quality: faceQuality,
        ear_left: earLeft, ear_right: earRight, ear_min: earMin, mar: marVal,
        is_blinking: isBlinking, is_mouth_wide: isMouthWide,
        error: "blend_filter_unavailable"
    ))
}
blendFilter.setValue(ciImage, forKey: kCIInputImageKey)
blendFilter.setValue(transparentBg, forKey: kCIInputBackgroundImageKey)
blendFilter.setValue(maskImage, forKey: kCIInputMaskImageKey)

guard let blended = blendFilter.outputImage?.cropped(to: extent),
      let fullCG = ciContext.createCGImage(blended, from: extent)
else {
    emitJSON(CutoutOutput(
        ok: false, cutout_path: nil, width: origW, height: origH,
        person_bbox_norm: nil, face_bbox_norm: faceBboxNorm, face_quality: faceQuality,
        ear_left: earLeft, ear_right: earRight, ear_min: earMin, mar: marVal,
        is_blinking: isBlinking, is_mouth_wide: isMouthWide,
        error: "failed_to_render_cutout"
    ))
}

var finalCG = fullCG
var personBboxNorm: [Double]? = nil

if let bounds = findAlphaBounds(cgImage: fullCG, threshold: 127) {
    let padPx = Double(origW) * padRatio
    let x0 = max(0, Int(floor(Double(bounds.origin.x) - padPx)))
    let y0 = max(0, Int(floor(Double(bounds.origin.y) - padPx)))
    let x1 = min(origW, Int(ceil(Double(bounds.maxX) + padPx)))
    let y1 = min(origH, Int(ceil(Double(bounds.maxY) + padPx)))
    let cropW = max(1, x1 - x0)
    let cropH = max(1, y1 - y0)

    personBboxNorm = [
        Double(x0) / Double(max(1, origW)),
        Double(y0) / Double(max(1, origH)),
        Double(cropW) / Double(max(1, origW)),
        Double(cropH) / Double(max(1, origH)),
    ]

    if !noCrop, let cropped = fullCG.cropping(to: CGRect(x: x0, y: y0, width: cropW, height: cropH)) {
        finalCG = cropped
    }
}

let resolvedOutPath = outPath ?? inputURL.deletingPathExtension().appendingPathExtension("cutout.png").path
let outURL = URL(fileURLWithPath: resolvedOutPath)
guard writePNG(cgImage: finalCG, to: outURL) else {
    emitJSON(CutoutOutput(
        ok: false, cutout_path: nil, width: finalCG.width, height: finalCG.height,
        person_bbox_norm: personBboxNorm, face_bbox_norm: faceBboxNorm, face_quality: faceQuality,
        ear_left: earLeft, ear_right: earRight, ear_min: earMin, mar: marVal,
        is_blinking: isBlinking, is_mouth_wide: isMouthWide,
        error: "failed_to_write_png"
    ))
}

emitJSON(CutoutOutput(
    ok: true,
    cutout_path: outURL.path,
    width: finalCG.width,
    height: finalCG.height,
    person_bbox_norm: personBboxNorm,
    face_bbox_norm: faceBboxNorm,
    face_quality: faceQuality,
    ear_left: earLeft,
    ear_right: earRight,
    ear_min: earMin,
    mar: marVal,
    is_blinking: isBlinking,
    is_mouth_wide: isMouthWide,
    error: nil
))
