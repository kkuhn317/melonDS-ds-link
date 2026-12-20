// SPDX-License-Identifier: GPL-3.0-or-later
#pragma once

#ifdef __linux__
#include <arpa/inet.h>
#include <poll.h>
#include <sys/socket.h>
#include <unistd.h>

#include <array>
#include <atomic>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <deque>
#include <vector>

namespace melonDS::Platform
{
inline constexpr unsigned DSRadioJoinTimeoutMs = 15;
inline constexpr unsigned DSRadioPlayTimeoutMs = 8;
inline constexpr unsigned DSRadioBootstrapTimeoutMs = 4;
inline std::atomic<unsigned> DSRadioReplyTimeoutMs {DSRadioJoinTimeoutMs};

class DSRadioBridge
{
public:
    explicit DSRadioBridge(int instance)
    {
        if (instance != 0 || !std::getenv("MELONDS_DS_RADIO"))
            return;

        int fd = socket(AF_INET, SOCK_DGRAM | SOCK_CLOEXEC | SOCK_NONBLOCK, 0);
        if (fd < 0)
            return;

        sockaddr_in address {};
        address.sin_family = AF_INET;
        address.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
        address.sin_port = htons(31988);
        if (bind(fd, reinterpret_cast<sockaddr*>(&address), sizeof(address)) == 0)
        {
            address.sin_port = htons(31987);
            if (connect(fd, reinterpret_cast<sockaddr*>(&address), sizeof(address)) == 0)
            {
                Socket = fd;
                return;
            }
        }
        close(fd);
        std::fprintf(stderr, "Could not open the melonDS local radio bridge.\n");
    }

    ~DSRadioBridge()
    {
        if (Socket >= 0)
            close(Socket);
    }

    bool Active() const { return Socket >= 0; }

    void MarkEnd()
    {
        if (!Active())
            return;
        std::array<u8, Header> packet {};
        packet[0] = 7;
        std::memcpy(packet.data() + 1, &Sequence, sizeof(Sequence));
        send(Socket, packet.data(), packet.size(), MSG_DONTWAIT);
    }

    int Transmit(u8 kind, const u8* data, int length, u64 timestamp)
    {
        if (length < 36 || length > MaxFrame)
            return 0;
        if (kind == 2)
        {
            ++Sequence;
            Reply.clear();
            // The Nintendo bootstrap polls reserve a 262 us reply slot.
            // A full gameplay-length wait on each miss stalls that exchange.
            const bool bootstrap = length >= 40 && (data[36] | (unsigned(data[37]) << 8)) == 262;
            if (bootstrap != BootstrapPoll)
                std::fprintf(stderr, "DS radio: %s reply timing active.\n",
                             bootstrap ? "4 ms bootstrap" : "standard");
            BootstrapPoll = bootstrap;
        }
        LastTransmitTimestamp = timestamp;
        const auto subtype = data[12] & 0xfc;
        if (kind == 1 && (subtype == 0xb0 || subtype == 0x10 || subtype == 0x30) && ManagementSent++ < 12)
            std::fprintf(stderr, "DS radio: melonDS sent management subtype 0x%02x on channel %u.\n",
                         subtype, data[9]);

        std::array<u8, Header + MaxFrame> message;
        message[0] = kind;
        std::memcpy(message.data() + 1, &Sequence, sizeof(Sequence));
        std::memcpy(message.data() + Header, data, length);
        return send(Socket, message.data(), Header + length, MSG_DONTWAIT) == Header + length ? length : 0;
    }

    int Receive(u8* data, u64* timestamp)
    {
        ReadAvailable();
        if (Management.empty())
            return 0;
        auto& packet = Management.front();
        const int length = packet.size();
        std::memcpy(data, packet.data(), length);
        Management.pop_front();
        // A nonzero timestamp gives external auth/association frames the
        // extended post-beacon receive window used by the regular MP transport.
        *timestamp = LastTransmitTimestamp ? LastTransmitTimestamp : 1;
        if (ManagementReceived++ < 12)
            std::fprintf(stderr, "DS radio: melonDS received management subtype 0x%02x on channel %u.\n",
                         data[12] & 0xfc, data[9]);
        return length;
    }

    u16 ReceiveReply(u8* data, u16 aidmask)
    {
        constexpr u16 ClientOne = 1 << 1;
        if (!(aidmask & ClientOne))
            return 0;
        const auto timeout = BootstrapPoll ? DSRadioBootstrapTimeoutMs
                                           : DSRadioReplyTimeoutMs.load(std::memory_order_relaxed);
        const auto deadline = std::chrono::steady_clock::now() + std::chrono::milliseconds(timeout);
        for (;;)
        {
            ReadAvailable();
            if (!Reply.empty())
            {
                std::memcpy(data, Reply.data(), Reply.size());
                Reply.clear();
                return ClientOne;
            }
            const auto timeLeft = std::chrono::ceil<std::chrono::milliseconds>(
                deadline - std::chrono::steady_clock::now());
            if (timeLeft.count() <= 0)
                return 0;
            pollfd pollFd {Socket, POLLIN, 0};
            if (poll(&pollFd, 1, timeLeft.count()) <= 0 || !(pollFd.revents & POLLIN))
                return 0;
        }
    }

private:
    static constexpr int Header = 5;
    static constexpr int MaxFrame = 1024;

    void ReadAvailable()
    {
        std::array<u8, Header + MaxFrame + 1> message;
        for (int index = 0; index < 64; ++index)
        {
            const auto length = recv(Socket, message.data(), message.size(), MSG_DONTWAIT);
            if (length < 0)
                break;
            if (length < Header + 36 || length > Header + MaxFrame)
                continue;

            const auto first = message.begin() + Header;
            const auto last = message.begin() + length;
            u32 sequence;
            std::memcpy(&sequence, message.data() + 1, sizeof(sequence));
            if (message[0] == 4 && Management.size() < 32)
                Management.emplace_back(first, last);
            else if (message[0] == 5 && sequence == Sequence && Reply.empty())
                Reply.assign(first, last);
        }
    }

    int Socket = -1;
    u32 Sequence = 0;
    bool BootstrapPoll = false;
    u64 LastTransmitTimestamp = 0;
    unsigned ManagementSent = 0;
    unsigned ManagementReceived = 0;
    std::deque<std::vector<u8>> Management;
    std::vector<u8> Reply;
};

inline DSRadioBridge& GetDSRadioBridge(int instance)
{
    thread_local DSRadioBridge bridge(instance);
    return bridge;
}
}
#endif
