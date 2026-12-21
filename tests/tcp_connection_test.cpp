// TcpConnection tests C-01 .. C-06 (docs/test-strategy.md, sections 4-6).
//
// Unlike tcp_server_test.cpp, these tests do not go through TcpServer and its I/O threads. Each
// test builds one TcpConnection directly on a connected loopback socket pair and drives a single
// EventLoop in the test thread, so the order of events is fixed by the test rather than by thread
// scheduling. Paths that depend on a full socket send buffer (partial writes, EAGAIN) are forced by
// shrinking the socket buffers instead of hoping that a large transfer happens to fill them.
// That makes the covered branches the same on every run.
#include "tinynet/TcpConnection.h"

#include <arpa/inet.h>
#include <netinet/in.h>
#include <poll.h>
#include <sys/socket.h>
#include <unistd.h>

#include <atomic>
#include <cerrno>
#include <chrono>
#include <functional>
#include <memory>
#include <string>
#include <thread>
#include <vector>

#include "test_util.h"
#include "tinynet/Buffer.h"
#include "tinynet/EventLoop.h"
#include "tinynet/InetAddress.h"

using namespace tinynet;
using namespace std::chrono_literals;

namespace {

// Returns {server_fd (non-blocking), client_fd (blocking)} connected over 127.0.0.1.
std::pair<int, int> make_loopback_pair() {
    const int listen_fd = ::socket(AF_INET, SOCK_STREAM | SOCK_CLOEXEC, 0);
    sockaddr_in addr{};
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    addr.sin_port = 0;
    ::bind(listen_fd, reinterpret_cast<sockaddr*>(&addr), sizeof(addr));
    ::listen(listen_fd, 1);
    socklen_t len = sizeof(addr);
    ::getsockname(listen_fd, reinterpret_cast<sockaddr*>(&addr), &len);

    const int client_fd = ::socket(AF_INET, SOCK_STREAM | SOCK_CLOEXEC, 0);
    ::connect(client_fd, reinterpret_cast<sockaddr*>(&addr), sizeof(addr));
    const int server_fd = ::accept4(listen_fd, nullptr, nullptr, SOCK_NONBLOCK | SOCK_CLOEXEC);
    ::close(listen_fd);
    return {server_fd, client_fd};
}

void set_buffer_size(int fd, int option, int bytes) { ::setsockopt(fd, SOL_SOCKET, option, &bytes, sizeof(bytes)); }

std::string pattern(std::size_t len) {
    std::string s(len, '\0');
    for (std::size_t i = 0; i < len; ++i) s[i] = static_cast<char>('a' + i % 26);
    return s;
}

// Reads from a blocking fd until EOF (or error) and returns everything read.
std::string read_until_eof(int fd) {
    std::string out;
    char buf[16 * 1024];
    ssize_t n;
    while ((n = ::read(fd, buf, sizeof(buf))) > 0) out.append(buf, static_cast<std::size_t>(n));
    return out;
}

struct ConnFixture {
    EventLoop loop;
    TcpConnectionPtr conn;
    int client = -1;
    int server = -1;

    int up = 0;
    int down = 0;
    int closed = 0;
    int write_complete = 0;
    std::vector<std::size_t> high_water;
    std::string received;  // bytes the server side got from the client

    explicit ConnFixture(bool small_socket_buffers = false) {
        auto [s, c] = make_loopback_pair();
        server = s;
        client = c;
        if (small_socket_buffers) {
            // Only the server's send buffer is shrunk. Until the client reads, a send can complete at
            // most (send buffer + client receive window) bytes, far less than the 1 MiB the tests
            // send, so a partial write is guaranteed. (Shrinking the client's receive buffer as well
            // made the later flush crawl at a few dozen KB/s because of tiny TCP windows.)
            set_buffer_size(server, SO_SNDBUF, 4096);
        }
        conn = std::make_shared<TcpConnection>(&loop, "test-conn", server, InetAddress::local_of(server),
                                               InetAddress::local_of(client));
        conn->set_connection_callback([this](const TcpConnectionPtr& c) { c->connected() ? ++up : ++down; });
        conn->set_message_callback([this](const TcpConnectionPtr&, Buffer* buf) {
            received += buf->retrieve_all_as_string();
        });
        conn->set_write_complete_callback([this](const TcpConnectionPtr&) { ++write_complete; });
        conn->set_close_callback([this](const TcpConnectionPtr&) { ++closed; });
        conn->connect_established();
    }

    ~ConnFixture() {
        // A connection that was shut down but not yet closed (state kDisconnecting) is finished the
        // normal way: the peer closes and the loop runs handle_close().
        if (!conn->connected() && closed == 0) {
            close_client();
            pump([&] { return closed == 1; });
        }
        // Same as TcpServer's shutdown path: a still-connected connection is closed by its owner.
        conn->connect_destroyed();
        conn.reset();
        if (client >= 0) ::close(client);
    }

    // Runs the loop until done() is true or the timeout expires. Returns whether done() became true.
    bool pump(const std::function<bool()>& done, std::chrono::milliseconds timeout = 3000ms) {
        bool ok = done();
        if (ok) return true;
        TimerId poll_timer = loop.run_every(1ms, [&] {
            if (done()) {
                ok = true;
                loop.quit();
            }
        });
        TimerId guard = loop.run_after(timeout, [&] { loop.quit(); });
        loop.loop();
        loop.cancel(poll_timer);
        loop.cancel(guard);
        return ok;
    }

    void close_client() {
        if (client >= 0) ::close(client);
        client = -1;
    }
};

}  // namespace

// C-01  EP send() while disconnected: ignored, and send(Buffer*) leaves the caller's buffer untouched
TEST(c01_send_after_peer_close_is_ignored) {
    ConnFixture fx;
    fx.close_client();
    CHECK(fx.pump([&] { return fx.down == 1; }));
    CHECK(!fx.conn->connected());

    fx.conn->send("late");
    Buffer buf;
    buf.append("also late");
    fx.conn->send(&buf);
    CHECK_EQ(buf.readable_bytes(), std::string("also late").size());  // not consumed
    CHECK_EQ(fx.conn->output_buffer()->readable_bytes(), 0u);
    CHECK_EQ(fx.closed, 1);
}

// C-01  EP send() while disconnecting (after shutdown): ignored, the peer only sees EOF
TEST(c01_send_after_shutdown_is_ignored) {
    ConnFixture fx;
    fx.conn->shutdown();  // output buffer empty -> FIN is sent immediately
    fx.conn->shutdown();  // already disconnecting: no-op
    fx.conn->send("must not arrive");
    CHECK(!fx.conn->connected());
    CHECK_EQ(read_until_eof(fx.client), std::string());
}

// C-01  EP send queued from another thread, but the connection closes before the loop runs it:
//       send_in_loop() must drop it. Covers both send(string_view) and send(Buffer*) across threads.
TEST(c01_cross_thread_send_dropped_after_close) {
    ConnFixture fx;
    fx.close_client();  // EOF is pending before the loop runs
    std::thread other([&] {
        fx.conn->send("queued text");
        Buffer buf;
        buf.append("queued buffer");
        fx.conn->send(&buf);  // copies and clears the buffer, then queues
        CHECK_EQ(buf.readable_bytes(), 0u);
    });
    other.join();
    // One loop iteration handles the socket event first (EOF -> closed), then the queued sends.
    CHECK(fx.pump([&] { return fx.down == 1; }));
    CHECK_EQ(fx.conn->output_buffer()->readable_bytes(), 0u);
}

// C-02  EP shutdown with a non-empty output buffer: everything is flushed before FIN.
//       Also: partial write (send buffer full), data queued behind it keeps its order, and the
//       high-water-mark callback fires exactly once when the buffered size crosses the mark (BVA).
TEST(c02_shutdown_flushes_pending_output_before_fin) {
    ConnFixture fx(/*small_socket_buffers=*/true);
    constexpr std::size_t kHighWater = 64 * 1024;
    fx.conn->set_high_water_mark_callback(
        [&](const TcpConnectionPtr&, std::size_t size) { fx.high_water.push_back(size); }, kHighWater);

    const std::string payload = pattern(1024 * 1024);
    fx.conn->send(payload);
    const std::size_t queued = fx.conn->output_buffer()->readable_bytes();
    CHECK(queued > 0);                 // partial write is guaranteed by the small buffers
    CHECK(queued < payload.size());    // ...but the first send did write something
    fx.conn->send("TAIL");             // must be appended behind the queued bytes, not sent directly
    fx.conn->shutdown();               // must wait for the flush
    CHECK(!fx.conn->connected());

    std::atomic<bool> reader_done{false};
    std::string got;
    std::thread reader([&] {
        got = read_until_eof(fx.client);
        reader_done = true;
    });
    CHECK(fx.pump([&] { return reader_done.load(); }));
    reader.join();

    CHECK_EQ(got.size(), payload.size() + 4);
    CHECK(got == payload + "TAIL");
    CHECK_EQ(fx.high_water.size(), 1u);
    CHECK(!fx.high_water.empty() && fx.high_water[0] >= kHighWater);
    CHECK_EQ(fx.write_complete, 1);
    CHECK_EQ(fx.conn->output_buffer()->readable_bytes(), 0u);
}

// C-02  EP non-empty output buffer drained while the connection stays open and no write-complete
//       callback is set (the path the echo server in tcp_server_test.cpp takes only when a partial
//       write happens to occur; covering it here makes coverage the same on every run)
TEST(c02_partial_write_drains_while_connected) {
    ConnFixture fx(/*small_socket_buffers=*/true);
    fx.conn->set_write_complete_callback(nullptr);
    const std::string payload = pattern(1024 * 1024);
    fx.conn->send(payload);
    CHECK(fx.conn->output_buffer()->readable_bytes() > 0);

    std::atomic<bool> reader_done{false};
    std::string got;
    std::thread reader([&] {
        char buf[16 * 1024];
        while (got.size() < payload.size()) {
            const ssize_t n = ::read(fx.client, buf, sizeof(buf));
            if (n <= 0) break;
            got.append(buf, static_cast<std::size_t>(n));
        }
        reader_done = true;
    });
    CHECK(fx.pump([&] { return reader_done.load() && fx.conn->output_buffer()->readable_bytes() == 0; }));
    reader.join();
    CHECK(got == payload);
    CHECK(fx.conn->connected());
    CHECK_EQ(fx.write_complete, 0);
}

// C-03  EP peer half-closes (EOF) after sending data: data is delivered, close callbacks run once,
//       and force_close() on a closed connection does nothing
TEST(c03_peer_half_close_closes_once) {
    ConnFixture fx;
    const std::string hello = "hello";
    CHECK_EQ(::send(fx.client, hello.data(), hello.size(), MSG_NOSIGNAL), static_cast<ssize_t>(hello.size()));
    ::shutdown(fx.client, SHUT_WR);

    CHECK(fx.pump([&] { return fx.down == 1; }));
    CHECK_EQ(fx.received, hello);
    CHECK_EQ(fx.closed, 1);
    CHECK_EQ(fx.up, 1);

    fx.conn->force_close();
    fx.pump([] { return false; }, 20ms);
    CHECK_EQ(fx.closed, 1);
    CHECK_EQ(fx.down, 1);
}

// C-03  force_close() on a live connection closes it through the loop, exactly once.
//       (The socket fd itself is closed only when the TcpConnection object is destroyed, so the
//       peer does not see EOF here; the test checks the connection's own state and callbacks.)
TEST(c03_force_close_closes_once) {
    ConnFixture fx;
    fx.conn->force_close();
    fx.conn->force_close();  // second call while the first is still queued
    CHECK(!fx.conn->connected());
    CHECK(fx.pump([&] { return fx.down == 1; }));
    fx.pump([] { return false; }, 20ms);
    CHECK_EQ(fx.closed, 1);
    CHECK_EQ(fx.down, 1);
}

// C-07  EP send() while kDisconnecting with output still queued: the data must be dropped, not
//       appended behind the queue and flushed before FIN (found by mutant M12, docs/mutation.md)
TEST(c07_send_while_disconnecting_is_dropped) {
    ConnFixture fx(/*small_socket_buffers=*/true);
    const std::string payload = pattern(1024 * 1024);
    fx.conn->send(payload);
    CHECK(fx.conn->output_buffer()->readable_bytes() > 0);
    fx.conn->shutdown();  // kDisconnecting, FIN waits for the flush
    const std::size_t queued = fx.conn->output_buffer()->readable_bytes();
    fx.conn->send("LATE");
    CHECK_EQ(fx.conn->output_buffer()->readable_bytes(), queued);

    std::atomic<bool> reader_done{false};
    std::string got;
    std::thread reader([&] {
        got = read_until_eof(fx.client);
        reader_done = true;
    });
    CHECK(fx.pump([&] { return reader_done.load(); }));
    reader.join();
    CHECK(got == payload);
}

// C-08  EP force_close() while kDisconnecting (shutdown waiting for a flush the peer never reads):
//       the connection closes at once instead of waiting forever (found by mutant M21)
TEST(c08_force_close_while_disconnecting) {
    ConnFixture fx(/*small_socket_buffers=*/true);
    fx.conn->send(pattern(1024 * 1024));
    CHECK(fx.conn->output_buffer()->readable_bytes() > 0);
    fx.conn->shutdown();
    fx.conn->force_close();
    CHECK(fx.pump([&] { return fx.down == 1; }));
    CHECK_EQ(fx.closed, 1);
}

// C-04  EP peer resets the connection: the next send fails with EPIPE/ECONNRESET, nothing is
//       buffered, and the connection is closed by the loop
TEST(c04_peer_reset_then_send) {
    ConnFixture fx;
    linger lg{1, 0};  // close() sends RST instead of FIN
    ::setsockopt(fx.client, SOL_SOCKET, SO_LINGER, &lg, sizeof(lg));
    fx.close_client();
    pollfd pfd{fx.server, POLLIN, 0};
    CHECK(::poll(&pfd, 1, 1000) == 1);  // wait until the RST has arrived

    fx.conn->send("into a reset connection");
    CHECK_EQ(fx.conn->output_buffer()->readable_bytes(), 0u);  // fault: not queued
    CHECK(fx.pump([&] { return fx.down == 1; }));
    CHECK_EQ(fx.closed, 1);
}

namespace {
// Makes close() on fd send RST instead of FIN, closes it, and waits until the RST reaches `peer`.
bool reset_and_wait(int& fd, int peer) {
    linger lg{1, 0};
    ::setsockopt(fd, SOL_SOCKET, SO_LINGER, &lg, sizeof(lg));
    ::close(fd);
    fd = -1;
    pollfd pfd{peer, POLLIN, 0};
    return ::poll(&pfd, 1, 1000) == 1;
}
}  // namespace

// C-04  EP peer resets while the server is only reading: read() fails with ECONNRESET, which is
//       handled as an error, and the connection is then closed by the loop
TEST(c04_peer_reset_while_reading) {
    ConnFixture fx;
    CHECK(reset_and_wait(fx.client, fx.server));
    CHECK(fx.pump([&] { return fx.down == 1; }));
    CHECK_EQ(fx.closed, 1);
}

// C-04  EP peer resets while output is still queued (risk D3: "shutdown with unsent data"): the
//       flush fails, the queued data is abandoned without a crash, and the connection is closed
TEST(c04_peer_reset_while_output_queued) {
    ConnFixture fx(/*small_socket_buffers=*/true);
    fx.conn->send(pattern(1024 * 1024));
    CHECK(fx.conn->output_buffer()->readable_bytes() > 0);
    CHECK(reset_and_wait(fx.client, fx.server));
    CHECK(fx.pump([&] { return fx.down == 1; }));
    CHECK_EQ(fx.closed, 1);
    CHECK(!fx.conn->connected());
}

// C-05  BVA output buffer empty but kernel send buffer already full: the direct send gets EAGAIN,
//       so all of the data is queued and later delivered in order
TEST(c05_send_with_full_socket_buffer_queues_all) {
    ConnFixture fx(/*small_socket_buffers=*/true);
    // Fill the kernel buffer behind the connection's back.
    std::string stuffed;
    const std::string chunk = pattern(4096);
    while (true) {
        const ssize_t n = ::send(fx.server, chunk.data(), chunk.size(), MSG_NOSIGNAL | MSG_DONTWAIT);
        if (n <= 0) break;
        stuffed.append(chunk.data(), static_cast<std::size_t>(n));
    }
    CHECK(!stuffed.empty());

    fx.conn->send("abc");
    CHECK_EQ(fx.conn->output_buffer()->readable_bytes(), 3u);  // nothing was written directly

    fx.conn->shutdown();
    std::atomic<bool> reader_done{false};
    std::string got;
    std::thread reader([&] {
        got = read_until_eof(fx.client);
        reader_done = true;
    });
    CHECK(fx.pump([&] { return reader_done.load(); }));
    reader.join();
    CHECK(got == stuffed + "abc");
}

// C-06  EP normal send: output buffer empty and the data fits, so it is written directly and the
//       write-complete callback is queued; the connection is still open when its owner destroys it
TEST(c06_direct_send_completes_and_owner_destroys_open_connection) {
    ConnFixture fx;
    fx.conn->send("ping");
    CHECK_EQ(fx.conn->output_buffer()->readable_bytes(), 0u);
    CHECK(fx.pump([&] { return fx.write_complete == 1; }));
    char buf[8] = {};
    CHECK_EQ(::read(fx.client, buf, sizeof(buf)), static_cast<ssize_t>(4));
    CHECK_EQ(std::string(buf, 4), std::string("ping"));
    CHECK(fx.conn->connected());
    // ~ConnFixture calls connect_destroyed() on a connected connection (owner-initiated close).
}

TEST_MAIN()
