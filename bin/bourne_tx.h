#ifndef BOURNE_TX_H
#define BOURNE_TX_H

#include "lsquic.h"

int bourne_tx_init(const char *ifname);
void bourne_tx_cleanup(void);
int bourne_packets_out(void *ctx, const struct lsquic_out_spec *specs,
                       unsigned count);

#endif
