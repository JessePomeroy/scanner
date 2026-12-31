import CoreGraphics
import Foundation

@main
struct VerifyCaptureMaskMapper {
    static func main() throws {
        let mapper = CaptureMaskCoordinateMapper()
        let polygon = [
            NormalizedMaskPoint(x: 0, y: 0),
            NormalizedMaskPoint(x: 1, y: 0),
            NormalizedMaskPoint(x: 1, y: 1)
        ]

        let identity = try mapper.imagePolygon(
            from: polygon,
            previewSize: CGSize(width: 300, height: 400),
            imageWidth: 1200,
            imageHeight: 1600
        )
        assertClose(identity[0].x, 0)
        assertClose(identity[0].y, 0)
        assertClose(identity[2].x, 1)
        assertClose(identity[2].y, 1)

        let tallPreview = try mapper.imagePolygon(
            from: polygon,
            previewSize: CGSize(width: 390, height: 844),
            imageWidth: 1440,
            imageHeight: 1920
        )
        precondition(tallPreview[0].x > 0)
        precondition(tallPreview[1].x < 1)
        assertClose(tallPreview[0].y, 0)
        assertClose(tallPreview[2].y, 1)

        do {
            _ = try mapper.imagePolygon(
                from: polygon,
                previewSize: .zero,
                imageWidth: 1440,
                imageHeight: 1920
            )
            assertionFailure("Expected invalid dimensions to fail")
        } catch CaptureMaskCoordinateMapperError.invalidDimensions {
            // Expected.
        }

        try verifyMaskReuse(mapper: mapper)
        print("Verified capture mask coordinate mapping")
    }

    /// A capture's photos alternate between two sizes under one outline. Every mask must be
    /// the bytes a fresh drawing gives, and only the first of each size may be drawn.
    private static func verifyMaskReuse(mapper: CaptureMaskCoordinateMapper) throws {
        let rasterizer = CaptureMaskRasterizer()
        let outline = (0..<120).map { step -> NormalizedMaskPoint in
            let angle = Double(step) / 120 * 2 * .pi
            return NormalizedMaskPoint(x: 0.5 + 0.35 * cos(angle), y: 0.5 + 0.3 * sin(angle))
        }
        var cache = CaptureMaskCache()
        var drawn = 0
        func mask(_ outline: [NormalizedMaskPoint], _ width: Int, _ height: Int) throws -> Data {
            let polygon = try mapper.imagePolygon(
                from: outline,
                previewSize: CGSize(width: 390, height: 844),
                imageWidth: width,
                imageHeight: height
            )
            return try cache.pngData(for: polygon, width: width, height: height) {
                drawn += 1
                return try rasterizer.pngData(for: $0, width: $1, height: $2)
            }
        }
        func fresh(_ outline: [NormalizedMaskPoint], _ width: Int, _ height: Int) throws -> Data {
            var empty = CaptureMaskCache()
            swap(&cache, &empty)
            defer { swap(&cache, &empty) }
            let count = drawn
            defer { drawn = count }
            return try mask(outline, width, height)
        }

        let sizes = [(3024, 4032), (1440, 1920)]
        let expected = try sizes.map { try fresh(outline, $0.0, $0.1) }
        precondition(expected[0] != expected[1])
        for photo in 0..<30 {
            let size = photo % 4 == 3 ? 1 : 0
            let png = try mask(outline, sizes[size].0, sizes[size].1)
            precondition(png == expected[size], "A reused mask differs from a drawn one")
        }
        precondition(drawn == 2, "Drew \(drawn) masks for two sizes")

        // Another size, a moved point, or another scan's outline is a new mask.
        var moved = outline
        moved[7] = NormalizedMaskPoint(x: moved[7].x - 0.01, y: moved[7].y)
        for (points, width, height) in [(outline, 4032, 3024), (moved, 1440, 1920), (polygonBox, 1440, 1920)] {
            let before = drawn
            let png = try mask(points, width, height)
            precondition(drawn == before + 1)
            let again = try fresh(points, width, height)
            precondition(png == again)
        }
        // Turning the photo on its side keeps the pixel count but needs its own mask.
        var turned = CaptureMaskCache()
        for (width, height) in [(40, 30), (30, 40), (40, 30), (40, 31)] {
            let png = turned.pngData(for: polygonBox, width: width, height: height) {
                Data("\($0.count) \($1) \($2)".utf8)
            }
            precondition(png == Data("3 \(width) \(height)".utf8), "Reused a mask of another size")
        }

        // The oldest is dropped, so a long session cannot collect masks.
        let before = drawn
        let redrawn = try mask(outline, sizes[0].0, sizes[0].1)
        precondition(redrawn == expected[0] && drawn == before + 1)

        // A failed drawing is not remembered.
        do {
            _ = try mask(Array(outline.prefix(2)), 1440, 1920)
            preconditionFailure("An outline with two points must fail")
        } catch CaptureMaskRasterizerError.insufficientPoints {}

        for (width, height) in sizes {
            var times: [Double] = []
            for _ in 0..<7 {
                let start = DispatchTime.now().uptimeNanoseconds
                _ = try fresh(outline, width, height)
                times.append(Double(DispatchTime.now().uptimeNanoseconds - start) / 1_000_000)
            }
            _ = try mask(outline, width, height)
            let start = DispatchTime.now().uptimeNanoseconds
            _ = try mask(outline, width, height)
            let reused = Double(DispatchTime.now().uptimeNanoseconds - start) / 1_000_000
            print(String(
                format: "TIMING mask %dx%d: drawn %.1f ms (median of 7), reused %.3f ms",
                width, height, times.sorted()[3], reused
            ))
        }
    }

    private static let polygonBox = [
        NormalizedMaskPoint(x: 0.3, y: 0.3),
        NormalizedMaskPoint(x: 0.7, y: 0.3),
        NormalizedMaskPoint(x: 0.7, y: 0.7)
    ]

    private static func assertClose(
        _ actual: Double,
        _ expected: Double,
        tolerance: Double = 0.000_001
    ) {
        precondition(abs(actual - expected) <= tolerance, "\(actual) != \(expected)")
    }
}
