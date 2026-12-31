import AppKit
import SceneKit
import simd

private enum MarkerVerificationError: Error {
    case failed(String)
}

/// Draws the whole path and every sample from scratch, one shape per marker. The app's
/// markers, which change piece by piece, must always end up looking like this.
private enum FullDrawing {
    static func path(_ points: [SIMD3<Float>]) -> [SCNNode] {
        var nodes: [SCNNode] = []
        for (index, point) in points.enumerated() {
            if index > 0 {
                let previous = points[index - 1]
                let delta = point - previous
                let length = simd_length(delta)
                if length > 0.001, length <= 1.25 {
                    let cylinder = SCNCylinder(radius: 0.006, height: CGFloat(length))
                    cylinder.radialSegmentCount = 6
                    cylinder.firstMaterial?.diffuse.contents = NSColor.systemCyan
                        .withAlphaComponent(0.7)
                    let node = SCNNode(geometry: cylinder)
                    node.simdPosition = (previous + point) / 2
                    node.simdOrientation = simd_quatf(
                        from: SIMD3<Float>(0, 1, 0),
                        to: delta / length
                    )
                    nodes.append(node)
                }
            }
            nodes.append(
                sphere(
                    radius: 0.018,
                    diffuse: .systemCyan,
                    emission: .systemCyan.withAlphaComponent(0.35),
                    at: point
                )
            )
        }
        return nodes
    }

    static func surface(_ samples: [SceneSurfaceSample]) -> [String: SCNNode] {
        Dictionary(uniqueKeysWithValues: samples.map { sample in
            let color: NSColor = sample.isWellCovered ? .systemGreen : .systemOrange
            return (
                "scene-surface-\(sample.id)",
                sphere(
                    radius: sample.isWellCovered ? 0.035 : 0.025,
                    diffuse: color.withAlphaComponent(0.8),
                    emission: color.withAlphaComponent(0.25),
                    at: sample.position
                )
            )
        })
    }

    private static func sphere(
        radius: CGFloat,
        diffuse: NSColor,
        emission: NSColor,
        at position: SIMD3<Float>
    ) -> SCNNode {
        let sphere = SCNSphere(radius: radius)
        sphere.segmentCount = 8
        sphere.firstMaterial?.diffuse.contents = diffuse
        sphere.firstMaterial?.emission.contents = emission
        let node = SCNNode(geometry: sphere)
        node.simdPosition = position
        return node
    }
}

@main
private enum SceneCoverageMarkersVerifier {
    static func main() throws {
        try verifySegmentShape()
        try verifyGrowthAndSlidingWindow()
        try verifyResets()
        try verifyGapsRepeatsAndDirections()
        try verifySurfaceSamples()
        print("Verified scene coverage markers")
    }

    private static func verifySegmentShape() throws {
        let cylinder = SCNCylinder(radius: 0.006, height: 1)
        cylinder.radialSegmentCount = 6
        let markers = SceneCoverageMarkers()
        markers.updateCameraPath([.zero, SIMD3<Float>(0, 1, 0)])
        // SceneKit applies the segment count when it commits the change.
        SCNTransaction.flush()
        guard let segment = pathNodes(markers).first(where: { !($0.geometry is SCNSphere) }),
              let shape = segment.geometry else {
            throw MarkerVerificationError.failed("Expected a segment between two points")
        }
        let expected = triangles(of: cylinder)
        let actual = triangles(of: shape)
        try require(!expected.isEmpty, "Expected to read the cylinder's surface")
        // The cylinder's flat ends also have a point in their middle, which changes nothing.
        let rim = expected.filter { hypot($0.position.x, $0.position.z) > 1e-5 }
        for (name, from, to) in [("missing", rim, actual), ("extra", actual, rim)] {
            for corner in from {
                try require(
                    to.contains {
                        simd_distance($0.position, corner.position) < 1e-5
                            && simd_distance($0.normal, corner.normal) < 1e-3
                    },
                    "Segment has a \(name) corner at \(corner.position), facing \(corner.normal)"
                )
            }
        }
        try require(
            abs(area(expected) - area(actual)) < 1e-6,
            "Expected the segment to have the cylinder's surface area"
        )
        for corner in stride(from: 0, to: actual.count, by: 3) {
            let edges = (
                actual[corner + 1].position - actual[corner].position,
                actual[corner + 2].position - actual[corner].position
            )
            try require(
                simd_dot(simd_cross(edges.0, edges.1), actual[corner].normal) > 0,
                "Expected every segment face to point outward"
            )
        }
    }

    private static func verifyGrowthAndSlidingWindow() throws {
        let markers = SceneCoverageMarkers()
        let walk = (0..<900).map { index in
            let angle = Float(index) * 0.13
            return SIMD3<Float>(cos(angle) * 2, sin(Float(index) * 0.7) * 0.1, angle * 0.4)
        }
        func window(_ count: Int) -> [SIMD3<Float>] {
            Array(walk[max(0, count - 300)..<count])
        }
        for count in 1...12 {
            markers.updateCameraPath(window(count))
            try requirePath(markers, window(count), "growing to \(count)")
        }
        markers.updateCameraPath(window(296))
        try requirePath(markers, window(296), "growing by many at once")
        for count in 297...306 {
            let before = pathNodes(markers)
            markers.updateCameraPath(window(count))
            try requirePath(markers, window(count), "photo \(count)")
            let known = Set(before.map(ObjectIdentifier.init))
            let created = pathNodes(markers).filter { !known.contains(ObjectIdentifier($0)) }
            try require(
                created.count == 2,
                "Expected photo \(count) to add one marker and one segment, not \(created.count)"
            )
        }
        for count in [309, 600, 900] {
            markers.updateCameraPath(window(count))
            try requirePath(markers, window(count), "skipping ahead to \(count)")
        }
        let shapes = Set(pathNodes(markers).compactMap(\.geometry).map(ObjectIdentifier.init))
        try require(shapes.count == 2, "Expected one shared shape per kind, not \(shapes.count)")
    }

    private static func verifyResets() throws {
        let first = (0..<8).map { SIMD3<Float>(Float($0) * 0.2, 0, 0) }
        let second = (0..<5).map { SIMD3<Float>(0, 0, Float($0) * 0.3 + 1) }
        let markers = SceneCoverageMarkers()
        markers.updateCameraPath(first)
        markers.updateSurfaceSamples([sample("a", x: 1)])
        markers.updateCameraPath([])
        markers.updateSurfaceSamples([])
        try requirePath(markers, [], "a new scan")
        try requireSurface(markers, [], "a new scan")
        markers.updateCameraPath(second)
        try requirePath(markers, second, "the scan after a reset")
        markers.updateCameraPath(first)
        try requirePath(markers, first, "another scan without an empty path between")
        markers.updateCameraPath(Array(first.prefix(3)))
        try requirePath(markers, Array(first.prefix(3)), "a path cut short")
        // The new scan starts exactly where the old one ended.
        let restart = [first[2], SIMD3<Float>(0.4, 0.5, 0)]
        markers.updateCameraPath(restart)
        try requirePath(markers, restart, "a scan starting at the old end")
    }

    private static func verifyGapsRepeatsAndDirections() throws {
        let points: [SIMD3<Float>] = [
            .zero, .zero, .zero,
            SIMD3(0, 1, 0), SIMD3(0, 0, 0), // straight up, straight down
            SIMD3(1.25, 0, 0), // the longest step that still connects
            SIMD3(2.51, 0, 0), // a jump
            SIMD3(2.5105, 0, 0), // too short to draw
            SIMD3(2.5105, 0.3, 0.4), SIMD3(2.5105, 0.3, 0.4),
            SIMD3(9, 9, 9), SIMD3(9.1, 9, 9), .zero, .zero
        ]
        let markers = SceneCoverageMarkers()
        for count in 1...points.count {
            markers.updateCameraPath(Array(points.prefix(count)))
            try requirePath(markers, Array(points.prefix(count)), "mixed step \(count)")
        }
        for dropped in 1..<points.count {
            let window = Array(points.dropFirst(dropped)) + Array(points.prefix(dropped))
            markers.updateCameraPath(window)
            try requirePath(markers, window, "mixed window \(dropped)")
        }
        let standing = [SIMD3<Float>](repeating: SIMD3(1, 1, 1), count: 300)
        markers.updateCameraPath(standing)
        let moving = Array(standing.dropFirst()) + [SIMD3<Float>(1, 1, 1.2)]
        markers.updateCameraPath(moving)
        try requirePath(markers, moving, "leaving a spot after 300 photos")
    }

    private static func verifySurfaceSamples() throws {
        let markers = SceneCoverageMarkers()
        var samples = (0..<180).map { sample("\($0)", x: Float($0) * 0.35) }
        markers.updateSurfaceSamples(samples)
        try requireSurface(markers, samples, "180 seen surfaces")

        // Seen again: it moves a little, turns green and becomes the newest.
        samples.remove(at: 40)
        samples.append(sample("40", x: 14.01, observations: 2, angles: 2))
        let before = surfaceNodes(markers)
        markers.updateSurfaceSamples(samples)
        try requireSurface(markers, samples, "orange turning green")
        let replaced = surfaceNodes(markers).filter { before[$0.key] !== $0.value }
        try require(
            Array(replaced.keys) == ["scene-surface-40"],
            "Expected only the changed surface to be redrawn, not \(replaced.count)"
        )

        // Seen again from the same side: more observations, still orange.
        samples[3] = sample("3", x: 1.06, observations: 5, angles: 1)
        markers.updateSurfaceSamples(samples)
        try requireSurface(markers, samples, "seen twice from one side")

        samples.removeFirst()
        samples.append(sample("new", x: -3))
        markers.updateSurfaceSamples(samples)
        try requireSurface(markers, samples, "the oldest leaving the list")

        samples = [sample("0", x: 7), sample("40", x: 14.01)]
        markers.updateSurfaceSamples(samples)
        try requireSurface(markers, samples, "most leaving, one returning, one back to orange")
        markers.updateSurfaceSamples([])
        try requireSurface(markers, [], "all leaving")
    }

    private static func sample(
        _ id: String,
        x: Float,
        observations: Int = 1,
        angles: Int = 1
    ) -> SceneSurfaceSample {
        SceneSurfaceSample(
            id: id,
            position: SIMD3<Float>(x, 0.2, -1),
            observationCount: observations,
            viewAngleBinCount: angles
        )
    }

    // MARK: Comparing drawings

    private static func pathNodes(_ markers: SceneCoverageMarkers) -> [SCNNode] {
        drawnNodes(under: "scene-camera-path", markers)
    }

    private static func surfaceNodes(_ markers: SceneCoverageMarkers) -> [String: SCNNode] {
        Dictionary(
            drawnNodes(under: "scene-surface-coverage", markers).map { ($0.name ?? "", $0) },
            uniquingKeysWith: { first, _ in first }
        )
    }

    private static func drawnNodes(under name: String, _ markers: SceneCoverageMarkers) -> [SCNNode] {
        var nodes: [SCNNode] = []
        markers.root.childNode(withName: name, recursively: false)?
            .enumerateChildNodes { node, _ in
                if node.geometry != nil {
                    nodes.append(node)
                }
            }
        return nodes
    }

    private static func requirePath(
        _ markers: SceneCoverageMarkers,
        _ points: [SIMD3<Float>],
        _ step: String
    ) throws {
        let actual = pathNodes(markers)
        let expected = FullDrawing.path(points)
        try require(
            actual.count == expected.count,
            "\(step): expected \(expected.count) path pieces, got \(actual.count)"
        )
        for (index, pair) in zip(actual, expected).enumerated() {
            try requireSameLook(pair.0, pair.1, "\(step), path piece \(index)")
        }
    }

    private static func requireSurface(
        _ markers: SceneCoverageMarkers,
        _ samples: [SceneSurfaceSample],
        _ step: String
    ) throws {
        let drawnCount = drawnNodes(under: "scene-surface-coverage", markers).count
        let actual = surfaceNodes(markers)
        let expected = FullDrawing.surface(samples)
        try require(
            drawnCount == expected.count && Set(actual.keys) == Set(expected.keys),
            "\(step): expected \(expected.count) surfaces, got \(drawnCount)"
        )
        for (name, node) in actual {
            try requireSameLook(node, expected[name]!, "\(step), \(name)")
        }
    }

    private static func requireSameLook(_ a: SCNNode, _ b: SCNNode, _ what: String) throws {
        // Where the shape's center, top and two sides are: position, size and orientation.
        for (first, second) in zip(landmarks(a), landmarks(b)) {
            try require(
                simd_distance(first, second) < 1e-5,
                "\(what): expected \(second), got \(first)"
            )
        }
        try require(
            (a.geometry as? SCNSphere)?.segmentCount == (b.geometry as? SCNSphere)?.segmentCount,
            "\(what): expected the same kind of shape"
        )
        try require(
            a.geometry?.materials.count == 1 && colors(a) == colors(b),
            "\(what): expected colors \(colors(b)), got \(colors(a))"
        )
    }

    private static func landmarks(_ node: SCNNode) -> [SIMD3<Float>] {
        let radius: Float
        let top: Float
        switch node.geometry {
        case let sphere as SCNSphere:
            radius = Float(sphere.radius)
            top = radius
        case let cylinder as SCNCylinder:
            radius = Float(cylinder.radius)
            top = Float(cylinder.height) / 2
        default:
            // The shared segment; verifySegmentShape checks its form.
            radius = 0.006
            top = 0.5
        }
        return [
            SIMD3<Float>.zero,
            SIMD3<Float>(0, top, 0),
            SIMD3<Float>(radius, 0, 0),
            SIMD3<Float>(0, 0, radius)
        ].map { point in
            let world = node.simdWorldTransform * SIMD4<Float>(point, 1)
            return SIMD3<Float>(world.x, world.y, world.z)
        }
    }

    private static func colors(_ node: SCNNode) -> [[Int]] {
        guard let material = node.geometry?.firstMaterial else { return [] }
        return [material.diffuse, material.emission].map { property in
            guard let color = (property.contents as? NSColor)?.usingColorSpace(.sRGB) else {
                return []
            }
            return [
                color.redComponent, color.greenComponent, color.blueComponent, color.alphaComponent
            ].map { Int(($0 * 1000).rounded()) }
        }
    }

    private struct Corner {
        let position: SIMD3<Float>
        let normal: SIMD3<Float>
    }

    /// Three corners per triangle, in drawing order.
    private static func triangles(of geometry: SCNGeometry) -> [Corner] {
        guard let vertices = geometry.sources(for: .vertex).first,
              let normals = geometry.sources(for: .normal).first else { return [] }
        return geometry.elements.flatMap { element -> [Corner] in
            guard element.primitiveType == .triangles else { return [] }
            return (0..<element.primitiveCount * 3).map { position in
                let at = position * element.bytesPerIndex
                let index = element.data.withUnsafeBytes { bytes in
                    element.bytesPerIndex == 2
                        ? Int(bytes.loadUnaligned(fromByteOffset: at, as: UInt16.self))
                        : Int(bytes.loadUnaligned(fromByteOffset: at, as: UInt32.self))
                }
                return Corner(position: vector(vertices, index), normal: vector(normals, index))
            }
        }
    }

    private static func vector(_ source: SCNGeometrySource, _ index: Int) -> SIMD3<Float> {
        source.data.withUnsafeBytes { bytes in
            let values = (0..<3).map { component -> Float in
                let at = source.dataOffset + index * source.dataStride
                    + component * source.bytesPerComponent
                return source.bytesPerComponent == 4
                    ? bytes.loadUnaligned(fromByteOffset: at, as: Float.self)
                    : Float(bytes.loadUnaligned(fromByteOffset: at, as: Double.self))
            }
            return SIMD3<Float>(values[0], values[1], values[2])
        }
    }

    private static func area(_ corners: [Corner]) -> Float {
        stride(from: 0, to: corners.count, by: 3).reduce(0) { total, first in
            total + simd_length(
                simd_cross(
                    corners[first + 1].position - corners[first].position,
                    corners[first + 2].position - corners[first].position
                )
            ) / 2
        }
    }

    private static func require(_ condition: Bool, _ message: @autoclosure () -> String) throws {
        if !condition {
            throw MarkerVerificationError.failed(message())
        }
    }
}
