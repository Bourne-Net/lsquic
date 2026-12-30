#include <errno.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <sys/queue.h>
#include <netinet/in.h>

#include "bourne.h"
#include "bourne_tx.h"
#include "test_common.h"

#include "../src/liblsquic/lsquic_logger.h"

#define BOURNE_TX_BATCH 32
#define BOURNE_TX_PAYLOAD_MAX 4096

static bourne_channel_t *g_ch;
static uint8_t g_payload[BOURNE_TX_BATCH][BOURNE_TX_PAYLOAD_MAX];

int
bourne_tx_init(const char *ifname)
{
    if (g_ch)
        return 0;
    if (!ifname || !ifname[0])
    {
        errno = EINVAL;
        return -1;
    }
    g_ch = bourne_open(ifname);
    if (!g_ch)
    {
        LSQ_ERROR("bourne_open(%s) failed: %s", ifname, strerror(errno));
        return -1;
    }
    LSQ_NOTICE("Bourne TX enabled on %s, max_payload=%u",
               ifname, bourne_max_payload(g_ch));
    return 0;
}

void
bourne_tx_cleanup(void)
{
    if (g_ch)
    {
        bourne_close(g_ch);
        g_ch = NULL;
    }
}

static int
flatten_iov(const struct lsquic_out_spec *spec, uint8_t *dst, uint32_t *len_out)
{
    uint32_t total = 0;
    size_t i;

    for (i = 0; i < spec->iovlen; ++i)
    {
        uint32_t n = (uint32_t) spec->iov[i].iov_len;
        if (total + n > BOURNE_TX_PAYLOAD_MAX)
            return -1;
        memcpy(dst + total, spec->iov[i].iov_base, n);
        total += n;
    }
    *len_out = total;
    return 0;
}

static int
fill_addrs(const struct lsquic_out_spec *spec, struct bourne_frame *frame)
{
    const struct sockaddr *local = spec->local_sa;
    const struct service_port *sport = spec->peer_ctx;

    if (!spec->dest_sa || spec->dest_sa->sa_family != AF_INET)
        return -1;
    memcpy(&frame->peer, spec->dest_sa, sizeof(frame->peer));

    if (local && local->sa_family == AF_INET)
        memcpy(&frame->local, local, sizeof(frame->local));
    else if (sport && sport->sp_local_addr.ss_family == AF_INET)
        memcpy(&frame->local, &sport->sp_local_addr, sizeof(frame->local));
    else
        return -1;
    return 0;
}

int
bourne_packets_out(void *ctx, const struct lsquic_out_spec *specs,
                   unsigned count)
{
    unsigned n = 0;
    (void) ctx;

    if (!g_ch)
    {
        errno = EBADF;
        return -1;
    }

    while (n < count)
    {
        struct bourne_frame frames[BOURNE_TX_BATCH];
        unsigned batch = 0;
        ssize_t sent;

        while (n + batch < count && batch < BOURNE_TX_BATCH)
        {
            const struct lsquic_out_spec *spec = &specs[n + batch];
            uint32_t len = 0;

            memset(&frames[batch], 0, sizeof(frames[batch]));
            if (flatten_iov(spec, g_payload[batch], &len) != 0 ||
                fill_addrs(spec, &frames[batch]) != 0)
            {
                errno = EINVAL;
                return n > 0 ? (int) n : -1;
            }
            if (len > bourne_max_payload(g_ch))
            {
                errno = EMSGSIZE;
                return n > 0 ? (int) n : -1;
            }
            frames[batch].data = g_payload[batch];
            frames[batch].len = len;
            ++batch;
        }

        sent = bourne_send(g_ch, frames, batch);
        if (sent < 0)
        {
            if (errno == EAGAIN)
                bourne_poll(g_ch);
            if (n == 0)
                return -1;
            errno = EAGAIN;
            return (int) n;
        }
        n += (unsigned) sent;
        if ((unsigned) sent < batch)
            break;
    }

    return (int) n;
}
