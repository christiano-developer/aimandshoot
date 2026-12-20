import Darwin
import Foundation

/// A connected AF_UNIX stream socket.
///
/// Before trusting the other end the client checks, like the server does,
/// that the peer runs as the same user (`getpeereid`). A socket file planted
/// by someone else could otherwise collect approvals meant for a real session.
final class UnixSocket: @unchecked Sendable {
    let fd: Int32
    private let writeLock = NSLock()
    private var closed = false
    private let closeLock = NSLock()

    private init(fd: Int32) { self.fd = fd }

    static func connect(path: String) throws -> UnixSocket {
        // The socket file itself must be ours and actually a socket.
        var st = stat()
        guard lstat(path, &st) == 0 else {
            throw LinkError(code: "not_found", message: "The session's socket is gone.")
        }
        guard (st.st_mode & mode_t(S_IFMT)) == mode_t(S_IFSOCK), st.st_uid == getuid() else {
            throw LinkError(code: "unsafe_socket", message: "The session socket isn't owned by you.")
        }

        let fd = Darwin.socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else { throw posixError("socket") }
        var on: Int32 = 1
        // A write to a closed peer must return EPIPE, not kill the app.
        setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &on, socklen_t(MemoryLayout<Int32>.size))

        var addr = sockaddr_un()
        addr.sun_family = sa_family_t(AF_UNIX)
        let bytes = Array(path.utf8)
        let capacity = MemoryLayout.size(ofValue: addr.sun_path)
        guard bytes.count < capacity else {
            Darwin.close(fd)
            throw LinkError(code: "path_too_long", message: "Socket path is too long.")
        }
        withUnsafeMutableBytes(of: &addr.sun_path) { raw in
            raw.copyBytes(from: bytes)
            raw[bytes.count] = 0
        }
        addr.sun_len = UInt8(MemoryLayout<sockaddr_un>.size)
        let len = socklen_t(MemoryLayout<sockaddr_un>.size)
        let rc = withUnsafePointer(to: &addr) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { Darwin.connect(fd, $0, len) }
        }
        guard rc == 0 else {
            let e = posixError("connect")
            Darwin.close(fd)
            throw e
        }

        var uid: uid_t = 0
        var gid: gid_t = 0
        guard getpeereid(fd, &uid, &gid) == 0, uid == getuid() else {
            Darwin.close(fd)
            throw LinkError(code: "peer_mismatch", message: "The session runs as another user.")
        }
        return UnixSocket(fd: fd)
    }

    func write(_ data: Data) throws {
        writeLock.lock()
        defer { writeLock.unlock() }
        try data.withUnsafeBytes { (buf: UnsafeRawBufferPointer) in
            guard var p = buf.baseAddress else { return }
            var left = buf.count
            while left > 0 {
                let n = Darwin.write(fd, p, left)
                if n < 0 {
                    if errno == EINTR { continue }
                    throw posixError("write")
                }
                left -= n
                p = p.advanced(by: n)
            }
        }
    }

    /// Blocking read; returns 0 at EOF.
    func read(into buffer: UnsafeMutableRawBufferPointer) -> Int {
        while true {
            let n = Darwin.read(fd, buffer.baseAddress, buffer.count)
            if n < 0 && errno == EINTR { continue }
            return n
        }
    }

    func close() {
        closeLock.lock()
        defer { closeLock.unlock() }
        guard !closed else { return }
        closed = true
        Darwin.shutdown(fd, SHUT_RDWR)
        Darwin.close(fd)
    }
}

func posixError(_ what: String) -> LinkError {
    LinkError(code: "posix", message: "\(what): \(String(cString: strerror(errno)))")
}
