import Foundation

/// Splits a byte stream into newline-terminated frames.
public struct LineFramer: Sendable {
    public static let maxLineBytes = 8 * 1024 * 1024
    private var buffer = Data()

    public init() {}

    /// Append bytes, return every complete line. Throws if a line grows past
    /// the limit — a stream that lost frame sync can't be trusted to regain it.
    public mutating func append(_ data: Data) throws -> [Data] {
        buffer.append(data)
        var lines: [Data] = []
        while let nl = buffer.firstIndex(of: 0x0A) {
            let line = buffer[buffer.startIndex..<nl]
            if !line.isEmpty { lines.append(Data(line)) }
            buffer.removeSubrange(buffer.startIndex...nl)
        }
        if buffer.count > LineFramer.maxLineBytes {
            throw LinkError(code: "bad_frame", message: "A frame exceeded the size limit.")
        }
        return lines
    }
}

public enum FrameCodec {
    public static func encodeRequest(id: Int, method: String, params: [String: JSONValue]) throws -> Data {
        let frame: JSONValue = .object([
            "id": .number(Double(id)),
            "type": "request",
            "method": .string(method),
            "params": .object(params),
        ])
        var data = try JSONEncoder().encode(frame)
        data.append(0x0A)
        return data
    }

    public static func decode(_ line: Data) throws -> Frame {
        try JSONDecoder().decode(Frame.self, from: line)
    }
}
