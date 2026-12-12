#include <chrono>
#include <cassert>
#include <cerrno>
#include <cstring>
#include <iostream>
#include <thread>
#include <string>
#include <set>

#include <fcntl.h>
#include <poll.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <sys/un.h>
#include <unistd.h>
#include "msgq/visionipc/visionipc.h"
#include "msgq/visionipc/visionipc_client.h"
#include "msgq/visionipc/visionipc_server.h"
#include "msgq/logger/logger.h"

static int connect_to_vipc_server(const std::string &name, bool blocking) {
  const std::string ipc_path = get_ipc_path(name);
  int socket_fd = ipc_connect(ipc_path.c_str());
  bool logged_retry = false;
  while (socket_fd < 0 && blocking) {
    if (!logged_retry) {
      std::cout << "VisionIpcClient connecting" << std::endl;
      logged_retry = true;
    }
    std::this_thread::sleep_for(std::chrono::milliseconds(20));
    socket_fd = ipc_connect(ipc_path.c_str());
  }
  return socket_fd;
}

static int connect_to_vipc_server_timeout(const std::string &name, int timeout_ms) {
  const std::string ipc_path = get_ipc_path(name);
#ifdef __APPLE__
  const int socket_fd = socket(AF_UNIX, SOCK_STREAM, 0);
#else
  const int socket_fd = socket(AF_UNIX, SOCK_SEQPACKET, 0);
#endif
  if (socket_fd < 0) return -1;

  struct sockaddr_un addr = {};
  addr.sun_family = AF_UNIX;
  if (ipc_path.size() >= sizeof(addr.sun_path)) {
    close(socket_fd);
    errno = ENAMETOOLONG;
    return -1;
  }
  std::memcpy(addr.sun_path, ipc_path.c_str(), ipc_path.size() + 1);

  const int flags = fcntl(socket_fd, F_GETFL, 0);
  if (flags < 0 || fcntl(socket_fd, F_SETFL, flags | O_NONBLOCK) < 0) {
    close(socket_fd);
    return -1;
  }

  int result = ::connect(socket_fd, reinterpret_cast<struct sockaddr *>(&addr), sizeof(addr));
  if (result < 0) {
    if (errno != EINPROGRESS && errno != EALREADY && errno != EAGAIN) {
      close(socket_fd);
      return -1;
    }

    struct pollfd descriptor = {};
    descriptor.fd = socket_fd;
    descriptor.events = POLLOUT;
    result = poll(&descriptor, 1, timeout_ms);
    if (result <= 0 || (descriptor.revents & (POLLERR | POLLHUP | POLLNVAL))) {
      close(socket_fd);
      if (result == 0) errno = ETIMEDOUT;
      return -1;
    }

    int socket_error = 0;
    socklen_t error_size = sizeof(socket_error);
    if (getsockopt(socket_fd, SOL_SOCKET, SO_ERROR, &socket_error, &error_size) != 0 || socket_error != 0) {
      close(socket_fd);
      if (socket_error != 0) errno = socket_error;
      return -1;
    }
  }

  if (fcntl(socket_fd, F_SETFL, flags) < 0) {
    close(socket_fd);
    return -1;
  }
  return socket_fd;
}

VisionIpcClient::VisionIpcClient(std::string name_, VisionStreamType type_, bool conflate) : name(name_), type(type_) {
  msg_ctx = Context::create();
  sock = SubSocket::create(msg_ctx, get_endpoint_name(name, type), "127.0.0.1", conflate, false);

  poller = Poller::create();
  poller->registerSocket(sock);
}

// Connect is not thread safe. Do not use the buffers while calling connect
bool VisionIpcClient::connect(bool blocking) {
  connected = false;

  // Cleanup old buffers on reconnect
  for (size_t i = 0; i < num_buffers; i++) {
    if (buffers[i].free() != 0) {
      LOGE("Failed to free buffer %zu", i);
    }
  }

  num_buffers = 0;

  int socket_fd = connect_to_vipc_server(name, blocking);
  if (socket_fd < 0) {
    return false;
  }
  // Send stream type to server to request FDs
  int r = ipc_sendrecv_with_fds(true, socket_fd, &type, sizeof(type), nullptr, 0, nullptr);
  assert(r == sizeof(type));

  // Get FDs
  int fds[VISIONIPC_MAX_FDS] = {};
  VisionBuf bufs[VISIONIPC_MAX_FDS] = {};
  r = ipc_sendrecv_with_fds(false, socket_fd, &bufs, sizeof(bufs), fds, VISIONIPC_MAX_FDS, &num_buffers);
  if (r < 0) {
    // only expected error is server shutting down
    assert(errno == ECONNRESET);
    close(socket_fd);
    return false;
  }

  assert(num_buffers >= 0);
  assert(r == sizeof(VisionBuf) * num_buffers);

  // Import buffers
  for (size_t i = 0; i < num_buffers; i++) {
    buffers[i] = bufs[i];
    buffers[i].fd = fds[i];
    buffers[i].import();
    buffers[i].init_yuv(buffers[i].width, buffers[i].height, buffers[i].stride, buffers[i].uv_offset);
  }

  close(socket_fd);
  connected = true;
  return true;
}

// Park View can outlive or race a local camerad restart. Unlike connect(),
// this opt-in path bounds the native FD handshake and treats timeout/short
// replies as a retryable failure instead of asserting or holding a worker.
bool VisionIpcClient::connect_with_timeout(int timeout_ms) {
  connected = false;

  for (size_t i = 0; i < num_buffers; i++) {
    if (buffers[i].free() != 0) {
      LOGE("Failed to free buffer %zu", i);
    }
  }
  num_buffers = 0;

  if (timeout_ms <= 0 || timeout_ms > 1000) {
    return false;
  }
  const auto deadline = std::chrono::steady_clock::now() + std::chrono::milliseconds(timeout_ms);
  int socket_fd = connect_to_vipc_server_timeout(name, timeout_ms);
  if (socket_fd < 0) {
    return false;
  }

  auto remaining_ms = [&]() {
    return std::chrono::duration_cast<std::chrono::milliseconds>(deadline - std::chrono::steady_clock::now()).count();
  };
  auto set_socket_timeout = [&](int option) {
    const int remaining = static_cast<int>(remaining_ms());
    if (remaining <= 0) return false;
    struct timeval timeout = {};
    timeout.tv_sec = remaining / 1000;
    timeout.tv_usec = (remaining % 1000) * 1000;
    return setsockopt(socket_fd, SOL_SOCKET, option, &timeout, sizeof(timeout)) == 0;
  };

  if (!set_socket_timeout(SO_SNDTIMEO)) {
    close(socket_fd);
    return false;
  }

  const int send_result = ipc_sendrecv_with_fds(true, socket_fd, &type, sizeof(type), nullptr, 0, nullptr);
  if (send_result != sizeof(type)) {
    close(socket_fd);
    return false;
  }
  if (!set_socket_timeout(SO_RCVTIMEO)) {
    close(socket_fd);
    return false;
  }

  int fds[VISIONIPC_MAX_FDS] = {};
  VisionBuf bufs[VISIONIPC_MAX_FDS] = {};
  const int recv_result = ipc_sendrecv_with_fds(false, socket_fd, &bufs, sizeof(bufs), fds,
                                                 VISIONIPC_MAX_FDS, &num_buffers);
  if (recv_result < 0 || num_buffers < 0 || num_buffers > VISIONIPC_MAX_FDS ||
      recv_result != static_cast<int>(sizeof(VisionBuf) * num_buffers)) {
    if (num_buffers > 0 && num_buffers <= VISIONIPC_MAX_FDS) {
      for (int i = 0; i < num_buffers; i++) {
        close(fds[i]);
      }
    }
    num_buffers = 0;
    close(socket_fd);
    return false;
  }

  for (size_t i = 0; i < static_cast<size_t>(num_buffers); i++) {
    buffers[i] = bufs[i];
    buffers[i].fd = fds[i];
    buffers[i].import();
    buffers[i].init_yuv(buffers[i].width, buffers[i].height, buffers[i].stride, buffers[i].uv_offset);
  }

  close(socket_fd);
  connected = true;
  return true;
}

VisionBuf * VisionIpcClient::recv(VisionIpcBufExtra * extra, const int timeout_ms) {
  auto p = poller->poll(timeout_ms);

  if (!p.size()) {
    return nullptr;
  }

  Message * r = sock->receive(true);
  if (r == nullptr) {
    return nullptr;
  }

  // Get buffer
  assert(r->getSize() == sizeof(VisionIpcPacket));
  VisionIpcPacket *packet = (VisionIpcPacket*)r->getData();

  // Check if packet index is out of bounds, indicating server has changed
  if (packet->idx >= num_buffers) {
    connected = false;
    delete r;
    return nullptr;
  }

  VisionBuf * buf = &buffers[packet->idx];

  if (buf->server_id != packet->server_id) {
    connected = false;
    delete r;
    return nullptr;
  }

  if (extra) {
    *extra = packet->extra;
  }

  if (buf->sync(VISIONBUF_SYNC_TO_DEVICE) != 0) {
    LOGE("Failed to sync buffer");
  }

  delete r;
  return buf;
}

std::set<VisionStreamType> VisionIpcClient::getAvailableStreams(const std::string &name, bool blocking) {
  int socket_fd = connect_to_vipc_server(name, blocking);
  if (socket_fd < 0) {
    return {};
  }
  // Send VISION_STREAM_MAX to server to request available streams
  int request = VISION_STREAM_MAX;
  int r = ipc_sendrecv_with_fds(true, socket_fd, &request, sizeof(request), nullptr, 0, nullptr);
  assert(r == sizeof(request));

  VisionStreamType available_streams[VISION_STREAM_MAX] = {};
  r = ipc_sendrecv_with_fds(false, socket_fd, &available_streams, sizeof(available_streams), nullptr, 0, nullptr);
  if (r < 0) {
    // only expected error is server shutting down
    assert(errno == ECONNRESET);
    close(socket_fd);
    return {};
  }

  assert(r % sizeof(VisionStreamType) == 0);
  close(socket_fd);
  return std::set<VisionStreamType>(available_streams, available_streams + r / sizeof(VisionStreamType));
}

VisionIpcClient::~VisionIpcClient() {
  for (size_t i = 0; i < num_buffers; i++) {
    if (buffers[i].free() != 0) {
      LOGE("Failed to free buffer %zu", i);
    }
  }

  delete sock;
  delete poller;
  delete msg_ctx;
}
