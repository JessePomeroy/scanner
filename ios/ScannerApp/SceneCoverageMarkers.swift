import SceneKit
import simd
#if canImport(UIKit)
import UIKit
private typealias MarkerColor = UIColor
#else
// The portable Swift checks compile this file on a Mac.
import AppKit
private typealias MarkerColor = NSColor
#endif

/// The camera's path and the seen surfaces, drawn in the live view of a Scene capture.
/// An accepted photo touches only the markers that changed, however long the scan is.
final class SceneCoverageMarkers {
    let root = SCNNode()
    private let pathRoot = SCNNode()
    private let surfaceRoot = SCNNode()
    private var shapes = MarkerShapes()
    private var renderedPath: [SIMD3<Float>] = []
    private var renderedSurfaceSamples: [SceneSurfaceSample] = []
    private var surfaceMarkers: [String: (sample: SceneSurfaceSample, node: SCNNode)] = [:]

    init() {
        pathRoot.name = "scene-camera-path"
        surfaceRoot.name = "scene-surface-coverage"
        root.addChildNode(pathRoot)
        root.addChildNode(surfaceRoot)
    }

    func updateCameraPath(_ points: [SIMD3<Float>]) {
        guard points != renderedPath else { return }
        // The list grows at its end and, once it is full, loses its oldest points.
        let droppedCount = renderedPath.indices.first {
            points.starts(with: renderedPath[$0...])
        } ?? renderedPath.count
        pathRoot.childNodes.prefix(droppedCount).forEach { $0.removeFromParentNode() }
        renderedPath.removeFirst(droppedCount)
        if renderedPath.isEmpty {
            // System colors differ between light and dark mode; look them up for each scan.
            shapes = MarkerShapes()
        }

        var lastMarker = pathRoot.childNodes.last
        for point in points.dropFirst(renderedPath.count) {
            if let previous = renderedPath.last,
               simd_distance(previous, point) > 0.001,
               simd_distance(previous, point) <= 1.25 {
                // Held by the marker it starts at, so both leave together.
                lastMarker?.addChildNode(pathSegment(along: point - previous))
            }
            let marker = SCNNode(geometry: shapes.pathMarker)
            marker.simdPosition = point
            pathRoot.addChildNode(marker)
            renderedPath.append(point)
            lastMarker = marker
        }
    }

    func updateSurfaceSamples(_ samples: [SceneSurfaceSample]) {
        guard samples != renderedSurfaceSamples else { return }
        var markers: [String: (sample: SceneSurfaceSample, node: SCNNode)] = [:]
        for sample in samples {
            if let current = surfaceMarkers[sample.id], current.sample == sample {
                markers[sample.id] = current
            } else {
                let node = surfaceMarker(for: sample)
                surfaceRoot.addChildNode(node)
                markers[sample.id] = (sample, node)
            }
        }
        for (id, old) in surfaceMarkers where markers[id]?.node !== old.node {
            old.node.removeFromParentNode()
        }
        surfaceMarkers = markers
        renderedSurfaceSamples = samples
    }

    private func surfaceMarker(for sample: SceneSurfaceSample) -> SCNNode {
        let node = SCNNode(
            geometry: sample.isWellCovered ? shapes.coveredSurface : shapes.seenSurface
        )
        node.name = "scene-surface-\(sample.id)"
        node.simdPosition = sample.position
        return node
    }

    private func pathSegment(along delta: SIMD3<Float>) -> SCNNode {
        let length = simd_length(delta)
        let node = SCNNode(geometry: shapes.pathSegment)
        node.simdPosition = delta / 2
        node.simdOrientation = simd_quatf(
            from: SIMD3<Float>(0, 1, 0),
            to: delta / length
        )
        node.simdScale = SIMD3<Float>(1, length, 1)
        return node
    }
}

/// One shape and material per kind of marker, so SceneKit can draw many of a kind at once.
private struct MarkerShapes {
    let pathMarker = sphere(
        radius: 0.018,
        diffuse: .systemCyan,
        emission: .systemCyan.withAlphaComponent(0.35)
    )
    let pathSegment = segment(radius: 0.006, color: .systemCyan.withAlphaComponent(0.7))
    let coveredSurface = sphere(
        radius: 0.035,
        diffuse: .systemGreen.withAlphaComponent(0.8),
        emission: .systemGreen.withAlphaComponent(0.25)
    )
    let seenSurface = sphere(
        radius: 0.025,
        diffuse: .systemOrange.withAlphaComponent(0.8),
        emission: .systemOrange.withAlphaComponent(0.25)
    )

    private static func sphere(
        radius: CGFloat,
        diffuse: MarkerColor,
        emission: MarkerColor
    ) -> SCNGeometry {
        let sphere = SCNSphere(radius: radius)
        sphere.segmentCount = 8
        sphere.firstMaterial?.diffuse.contents = diffuse
        sphere.firstMaterial?.emission.contents = emission
        return sphere
    }

    /// A closed six-sided cylinder, one metre tall. `SCNCylinder` looks the same but draws
    /// its side and its two ends separately, three times the work for each segment.
    private static func segment(radius: Float, color: MarkerColor) -> SCNGeometry {
        let directions = (0...6).map { corner in
            let angle = Float(corner) * .pi / 3
            return SIMD3<Float>(sin(angle), 0, cos(angle))
        }
        var vertices: [SCNVector3] = []
        var normals: [SCNVector3] = []
        var indices: [UInt16] = []
        func add(_ direction: SIMD3<Float>, y: Float, normal: SIMD3<Float>) {
            vertices.append(SCNVector3(direction.x * radius, y, direction.z * radius))
            normals.append(SCNVector3(normal.x, normal.y, normal.z))
        }

        for direction in directions {
            add(direction, y: -0.5, normal: direction)
            add(direction, y: 0.5, normal: direction)
        }
        for side in 0..<UInt16(6) {
            let bottom = side * 2
            indices += [bottom, bottom + 2, bottom + 1, bottom + 1, bottom + 2, bottom + 3]
        }
        for end: Float in [-1, 1] {
            let first = UInt16(vertices.count)
            for direction in directions.dropLast() {
                add(direction, y: end / 2, normal: SIMD3<Float>(0, end, 0))
            }
            for corner in first + 1..<first + 5 {
                indices += end > 0
                    ? [first, corner, corner + 1]
                    : [first, corner + 1, corner]
            }
        }

        let geometry = SCNGeometry(
            sources: [SCNGeometrySource(vertices: vertices), SCNGeometrySource(normals: normals)],
            elements: [SCNGeometryElement(indices: indices, primitiveType: .triangles)]
        )
        let material = SCNMaterial()
        material.diffuse.contents = color
        geometry.materials = [material]
        return geometry
    }
}
