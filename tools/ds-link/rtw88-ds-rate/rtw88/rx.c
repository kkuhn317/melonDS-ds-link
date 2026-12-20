// SPDX-License-Identifier: GPL-2.0 OR BSD-3-Clause
/* Copyright(c) 2018-2019  Realtek Corporation
 */

#include <linux/crc32.h>
#include <linux/unaligned.h>

#include "main.h"
#include "hci.h"
#include "reg.h"
#include "tx.h"
#include "mac.h"
#include "rx.h"
#include "ps.h"
#include "debug.h"
#include "fw.h"

static bool ds_kernel_poll_reply;
module_param(ds_kernel_poll_reply, bool, 0400);
MODULE_PARM_DESC(ds_kernel_poll_reply, "Measure driver-side DSi startup replies");

#define DS_POLL_REPLY_LIMIT 96
static atomic_t ds_poll_reply_budget = ATOMIC_INIT(DS_POLL_REPLY_LIMIT);
static atomic_t ds_long_poll_count = ATOMIC_INIT(0);

static void rtw_ds_test_startup_profile(u8 *payload, u16 count)
{
	static const u8 name[] = "melonDS";
	int i;

	payload[0] = 0x1f;
	payload[1] = 0x0d;
	put_unaligned_le16(0x94 + count, payload + 2);
	put_unaligned_le16(1, payload + 6);
	put_unaligned_le16(0xffff, payload + 8);
	put_unaligned_le16(0x051a, payload + 10);
	for (i = 0; i < sizeof(name) - 1; i++)
		put_unaligned_le16(name[i], payload + 12 + 2 * i);
	ether_addr_copy(payload + 32, ds_link_emulator_addr);
	put_unaligned_le16(3, payload + 42);
	put_unaligned_le16(count, payload + 64);
}

static void rtw_ds_test_poll_reply(struct rtw_dev *rtwdev, const struct sk_buff *poll)
{
	static const u8 poll_group[ETH_ALEN] = { 3, 9, 0xbf, 0, 0, 0 };
	static const u8 reply_group[ETH_ALEN] = { 3, 9, 0xbf, 0, 0, 0x10 };
	struct rtw_tx_pkt_info info = {
		.rate = DESC_RATE2M,
		.rate_id = RTW_RATEID_B_20M,
		.use_rate = true,
		.dis_rate_fallback = true,
		.short_gi = true,
		.nav_use_hdr = true,
		.bmc = true, /* A multiplayer reply expects a group CF-Ack, not a unicast ACK. */
		.ls = true,
	};
	const struct ieee80211_hdr *request = (const void *)poll->data;
	const u32 desc_size = rtwdev->chip->tx_pkt_desc_sz;
	struct ieee80211_hdr *response;
	struct sk_buff *reply;
	u16 long_poll_count = 0;
	u32 reply_len;
	int remaining;

	if (!(READ_ONCE(rtwdev->dm_info.rrsr_val_init) & BIT_RRSR_SHORT_PREAMBLE) ||
	    rtwdev->hci.type != RTW_HCI_TYPE_USB ||
	    rtwdev->chip->id != RTW_CHIP_TYPE_8822B ||
	    (poll->len != 34 && poll->len != 290) ||
	    request->frame_control != cpu_to_le16(0x0228) ||
	    !ether_addr_equal_unaligned(request->addr1, poll_group) ||
	    !ether_addr_equal_unaligned(request->addr2, ds_link_console_addr) ||
	    !ether_addr_equal_unaligned(request->addr3, ds_link_console_addr) ||
	    get_unaligned_le16(poll->data + 24) != 478 ||
	    !(get_unaligned_le16(poll->data + 26) & BIT(1)) ||
	    (crc32_le(~0U, poll->data, poll->len - 4) ^ ~0U) !=
	    get_unaligned_le32(poll->data + poll->len - 4))
		return;

	remaining = atomic_dec_if_positive(&ds_poll_reply_budget);
	if (remaining < 0)
		return;

	/* The reference sends one short reply to a long poll before the profile. */
	if (poll->len == 290)
		long_poll_count = atomic_inc_return(&ds_long_poll_count) - 1;
	reply_len = 26;
	if (remaining == DS_POLL_REPLY_LIMIT - 1)
		reply_len = 24;
	else if (long_poll_count)
		reply_len = 90;
	reply = dev_alloc_skb(desc_size + reply_len);
	if (!reply)
		return;

	skb_reserve(reply, desc_size);
	response = skb_put_zero(reply, reply_len);
	response->frame_control = cpu_to_le16(reply_len == 24 ? 0x1158 : 0x1118);
	response->duration_id = cpu_to_le16(510 - (reply_len - 24) * 4);
	if (reply_len == 90)
		rtw_ds_test_startup_profile(reply->data + 24, long_poll_count);
	ether_addr_copy(response->addr1, ds_link_console_addr);
	ether_addr_copy(response->addr2, ds_link_emulator_addr);
	ether_addr_copy(response->addr3, reply_group);
	info.seq = 16 + DS_POLL_REPLY_LIMIT - 1 - remaining;
	response->seq_ctrl = cpu_to_le16(info.seq << 4);
	memset(reply->cb, 0, sizeof(reply->cb));
	IEEE80211_SKB_CB(reply)->flags = IEEE80211_TX_CTL_NO_ACK | IEEE80211_TX_CTL_INJECTED;
	reply->priority = TX_DESC_QSEL_TID6;
	skb_set_queue_mapping(reply, IEEE80211_AC_VO);
	info.tx_pkt_size = reply->len;
	info.offset = desc_size;

	if (rtw_hci_tx_write(rtwdev, &info, reply)) {
		dev_kfree_skb_any(reply);
		return;
	}

	rtw_hci_tx_kick_off(rtwdev);
}

void rtw_rx_stats(struct rtw_dev *rtwdev, struct ieee80211_vif *vif,
		  struct sk_buff *skb)
{
	struct ieee80211_hdr *hdr;
	struct rtw_vif *rtwvif;

	if (unlikely(ds_kernel_poll_reply))
		rtw_ds_test_poll_reply(rtwdev, skb);

	hdr = (struct ieee80211_hdr *)skb->data;

	if (!ieee80211_is_data(hdr->frame_control))
		return;

	if (!is_broadcast_ether_addr(hdr->addr1) &&
	    !is_multicast_ether_addr(hdr->addr1)) {
		rtwdev->stats.rx_unicast += skb->len;
		rtwdev->stats.rx_cnt++;
		if (vif) {
			rtwvif = (struct rtw_vif *)vif->drv_priv;
			rtwvif->stats.rx_unicast += skb->len;
			rtwvif->stats.rx_cnt++;
		}
	}
}
EXPORT_SYMBOL(rtw_rx_stats);

struct rtw_rx_addr_match_data {
	struct rtw_dev *rtwdev;
	struct ieee80211_hdr *hdr;
	struct rtw_rx_pkt_stat *pkt_stat;
	u8 *bssid;
};

static void rtw_rx_phy_stat(struct rtw_dev *rtwdev,
			    struct rtw_rx_pkt_stat *pkt_stat,
			    struct ieee80211_hdr *hdr)
{
	struct rtw_dm_info *dm_info = &rtwdev->dm_info;
	struct rtw_pkt_count *cur_pkt_cnt = &dm_info->cur_pkt_count;
	u8 rate_ss, rate_ss_evm, evm_id;
	u8 i, idx;

	dm_info->curr_rx_rate = pkt_stat->rate;

	if (ieee80211_is_beacon(hdr->frame_control))
		cur_pkt_cnt->num_bcn_pkt++;

	switch (pkt_stat->rate) {
	case DESC_RATE1M...DESC_RATE11M:
		goto pkt_num;
	case DESC_RATE6M...DESC_RATE54M:
		rate_ss = 0;
		rate_ss_evm = 1;
		evm_id = RTW_EVM_OFDM;
		break;
	case DESC_RATEMCS0...DESC_RATEMCS7:
	case DESC_RATEVHT1SS_MCS0...DESC_RATEVHT1SS_MCS9:
		rate_ss = 1;
		rate_ss_evm = 1;
		evm_id = RTW_EVM_1SS;
		break;
	case DESC_RATEMCS8...DESC_RATEMCS15:
	case DESC_RATEVHT2SS_MCS0...DESC_RATEVHT2SS_MCS9:
		rate_ss = 2;
		rate_ss_evm = 2;
		evm_id = RTW_EVM_2SS_A;
		break;
	case DESC_RATEMCS16...DESC_RATEMCS23:
	case DESC_RATEVHT3SS_MCS0...DESC_RATEVHT3SS_MCS9:
		rate_ss = 3;
		rate_ss_evm = 3;
		evm_id = RTW_EVM_3SS_A;
		break;
	default:
		rtw_warn(rtwdev, "unknown pkt rate = %d\n", pkt_stat->rate);
		return;
	}

	for (i = 0; i < rate_ss_evm; i++) {
		idx = evm_id + i;
		ewma_evm_add(&dm_info->ewma_evm[idx],
			     dm_info->rx_evm_dbm[i]);
	}

	for (i = 0; i < rtwdev->hal.rf_path_num; i++) {
		idx = RTW_SNR_OFDM_A + 4 * rate_ss + i;
		ewma_snr_add(&dm_info->ewma_snr[idx],
			     dm_info->rx_snr[i]);
	}
pkt_num:
	cur_pkt_cnt->num_qry_pkt[pkt_stat->rate]++;
}

static void rtw_rx_addr_match_iter(void *data, u8 *mac,
				   struct ieee80211_vif *vif)
{
	struct rtw_rx_addr_match_data *iter_data = data;
	struct ieee80211_sta *sta;
	struct ieee80211_hdr *hdr = iter_data->hdr;
	struct rtw_dev *rtwdev = iter_data->rtwdev;
	struct rtw_sta_info *si;
	struct rtw_rx_pkt_stat *pkt_stat = iter_data->pkt_stat;
	u8 *bssid = iter_data->bssid;

	if (!ether_addr_equal(vif->bss_conf.bssid, bssid))
		return;

	if (!(ether_addr_equal(vif->addr, hdr->addr1) ||
	      ieee80211_is_beacon(hdr->frame_control)))
		return;

	rtw_rx_phy_stat(rtwdev, pkt_stat, hdr);
	sta = ieee80211_find_sta_by_ifaddr(rtwdev->hw, hdr->addr2,
					   vif->addr);
	if (!sta)
		return;

	si = (struct rtw_sta_info *)sta->drv_priv;
	ewma_rssi_add(&si->avg_rssi, pkt_stat->rssi);
}

static void rtw_rx_addr_match(struct rtw_dev *rtwdev,
			      struct rtw_rx_pkt_stat *pkt_stat,
			      struct ieee80211_hdr *hdr)
{
	struct rtw_rx_addr_match_data data = {};

	if (pkt_stat->crc_err || pkt_stat->icv_err || !pkt_stat->phy_status ||
	    ieee80211_is_ctl(hdr->frame_control))
		return;

	data.rtwdev = rtwdev;
	data.hdr = hdr;
	data.pkt_stat = pkt_stat;
	data.bssid = get_hdr_bssid(hdr);

	rtw_iterate_vifs_atomic(rtwdev, rtw_rx_addr_match_iter, &data);
}

static void rtw_set_rx_freq_by_pktstat(struct rtw_rx_pkt_stat *pkt_stat,
				       struct ieee80211_rx_status *rx_status)
{
	rx_status->freq = pkt_stat->freq;
	rx_status->band = pkt_stat->band;
}

void rtw_update_rx_freq_from_ie(struct rtw_dev *rtwdev, struct sk_buff *skb,
				struct ieee80211_rx_status *rx_status,
				struct rtw_rx_pkt_stat *pkt_stat)
{
	struct ieee80211_mgmt *mgmt = (struct ieee80211_mgmt *)skb->data;
	int channel = rtwdev->hal.current_channel;
	size_t hdr_len, ielen;
	int channel_number;
	u8 *variable;

	if (!test_bit(RTW_FLAG_SCANNING, rtwdev->flags))
		goto fill_rx_status;

	if (ieee80211_is_beacon(mgmt->frame_control)) {
		variable = mgmt->u.beacon.variable;
		hdr_len = offsetof(struct ieee80211_mgmt,
				   u.beacon.variable);
	} else if (ieee80211_is_probe_resp(mgmt->frame_control)) {
		variable = mgmt->u.probe_resp.variable;
		hdr_len = offsetof(struct ieee80211_mgmt,
				   u.probe_resp.variable);
	} else {
		goto fill_rx_status;
	}

	if (skb->len > hdr_len)
		ielen = skb->len - hdr_len;
	else
		goto fill_rx_status;

	channel_number = cfg80211_get_ies_channel_number(variable, ielen,
							 NL80211_BAND_2GHZ);
	if (channel_number != -1)
		channel = channel_number;

fill_rx_status:
	rtw_set_rx_freq_band(pkt_stat, channel);
	rtw_set_rx_freq_by_pktstat(pkt_stat, rx_status);
}
EXPORT_SYMBOL(rtw_update_rx_freq_from_ie);

static void rtw_rx_fill_rx_status(struct rtw_dev *rtwdev,
				  struct rtw_rx_pkt_stat *pkt_stat,
				  struct ieee80211_hdr *hdr,
				  struct ieee80211_rx_status *rx_status)
{
	struct ieee80211_hw *hw = rtwdev->hw;
	u8 path;

	memset(rx_status, 0, sizeof(*rx_status));
	rx_status->freq = hw->conf.chandef.chan->center_freq;
	rx_status->band = hw->conf.chandef.chan->band;
	if (rtw_fw_feature_check(&rtwdev->fw, FW_FEATURE_SCAN_OFFLOAD) &&
	    test_bit(RTW_FLAG_SCANNING, rtwdev->flags))
		rtw_set_rx_freq_by_pktstat(pkt_stat, rx_status);
	if (pkt_stat->crc_err)
		rx_status->flag |= RX_FLAG_FAILED_FCS_CRC;
	if (pkt_stat->decrypted)
		rx_status->flag |= RX_FLAG_DECRYPTED;

	if (pkt_stat->rate >= DESC_RATEVHT1SS_MCS0)
		rx_status->encoding = RX_ENC_VHT;
	else if (pkt_stat->rate >= DESC_RATEMCS0)
		rx_status->encoding = RX_ENC_HT;

	if (rx_status->band == NL80211_BAND_5GHZ &&
	    pkt_stat->rate >= DESC_RATE6M &&
	    pkt_stat->rate <= DESC_RATE54M) {
		rx_status->rate_idx = pkt_stat->rate - DESC_RATE6M;
	} else if (rx_status->band == NL80211_BAND_2GHZ &&
		   pkt_stat->rate >= DESC_RATE1M &&
		   pkt_stat->rate <= DESC_RATE54M) {
		rx_status->rate_idx = pkt_stat->rate - DESC_RATE1M;
	} else if (pkt_stat->rate >= DESC_RATEMCS0) {
		rtw_desc_to_mcsrate(pkt_stat->rate, &rx_status->rate_idx,
				    &rx_status->nss);
	}

	rx_status->flag |= RX_FLAG_MACTIME_START;
	rx_status->mactime = pkt_stat->tsf_low;

	if (pkt_stat->bw == RTW_CHANNEL_WIDTH_80)
		rx_status->bw = RATE_INFO_BW_80;
	else if (pkt_stat->bw == RTW_CHANNEL_WIDTH_40)
		rx_status->bw = RATE_INFO_BW_40;
	else
		rx_status->bw = RATE_INFO_BW_20;

	if (pkt_stat->phy_status) {
		rx_status->signal = pkt_stat->signal_power;
		for (path = 0; path < rtwdev->hal.rf_path_num; path++) {
			rx_status->chains |= BIT(path);
			rx_status->chain_signal[path] = pkt_stat->rx_power[path];
		}
	} else {
		rx_status->flag |= RX_FLAG_NO_SIGNAL_VAL;
	}

	rtw_rx_addr_match(rtwdev, pkt_stat, hdr);

	/* Rtl8723cs driver checks for size < 14 or size > 8192 and
	 * simply drops the packet.
	 */
	if (rtwdev->chip->id == RTW_CHIP_TYPE_8703B && pkt_stat->pkt_len == 0) {
		rx_status->flag |= RX_FLAG_NO_PSDU;
		rtw_dbg(rtwdev, RTW_DBG_RX, "zero length packet");
	}
}

int rtw_rx_query_rx_desc(struct rtw_dev *rtwdev, void *rx_desc8,
			 struct rtw_rx_pkt_stat *pkt_stat,
			 struct ieee80211_rx_status *rx_status)
{
	u32 desc_sz = rtwdev->chip->rx_pkt_desc_sz;
	struct rtw_rx_desc *rx_desc = rx_desc8;
	struct ieee80211_hdr *hdr;
	u32 enc_type, swdec;
	void *phy_status;

	memset(pkt_stat, 0, sizeof(*pkt_stat));

	pkt_stat->pkt_len = le32_get_bits(rx_desc->w0, RTW_RX_DESC_W0_PKT_LEN);
	pkt_stat->crc_err = le32_get_bits(rx_desc->w0, RTW_RX_DESC_W0_CRC32);
	pkt_stat->icv_err = le32_get_bits(rx_desc->w0, RTW_RX_DESC_W0_ICV_ERR);
	pkt_stat->drv_info_sz = le32_get_bits(rx_desc->w0,
					      RTW_RX_DESC_W0_DRV_INFO_SIZE);
	enc_type = le32_get_bits(rx_desc->w0, RTW_RX_DESC_W0_ENC_TYPE);
	pkt_stat->shift = le32_get_bits(rx_desc->w0, RTW_RX_DESC_W0_SHIFT);
	pkt_stat->phy_status = le32_get_bits(rx_desc->w0, RTW_RX_DESC_W0_PHYST);
	swdec = le32_get_bits(rx_desc->w0, RTW_RX_DESC_W0_SWDEC);
	pkt_stat->decrypted = !swdec && enc_type != RX_DESC_ENC_NONE;

	pkt_stat->cam_id = le32_get_bits(rx_desc->w1, RTW_RX_DESC_W1_MACID);

	pkt_stat->is_c2h = le32_get_bits(rx_desc->w2, RTW_RX_DESC_W2_C2H);
	pkt_stat->ppdu_cnt = le32_get_bits(rx_desc->w2, RTW_RX_DESC_W2_PPDU_CNT);

	pkt_stat->rate = le32_get_bits(rx_desc->w3, RTW_RX_DESC_W3_RX_RATE);

	pkt_stat->bw = le32_get_bits(rx_desc->w4, RTW_RX_DESC_W4_BW);

	pkt_stat->tsf_low = le32_get_bits(rx_desc->w5, RTW_RX_DESC_W5_TSFL);

	if (unlikely(pkt_stat->rate >= DESC_RATE_MAX))
		return -EINVAL;

	if (unlikely(pkt_stat->drv_info_sz &&
		     pkt_stat->drv_info_sz != PHY_STATUS_SIZE))
		return -EINVAL;

	if (unlikely(pkt_stat->phy_status && !pkt_stat->drv_info_sz))
		return -EINVAL;

	if (unlikely(pkt_stat->pkt_len > IEEE80211_MAX_MPDU_LEN_VHT_11454))
		return -EINVAL;

	/* drv_info_sz is in unit of 8-bytes */
	pkt_stat->drv_info_sz *= 8;

	/* c2h cmd pkt's rx/phy status is not interested */
	if (pkt_stat->is_c2h)
		return 0;

	if (unlikely(pkt_stat->pkt_len <= FCS_LEN))
		return -EINVAL;

	phy_status = rx_desc8 + desc_sz + pkt_stat->shift;
	hdr = phy_status + pkt_stat->drv_info_sz;
	pkt_stat->hdr = hdr;

	if (pkt_stat->phy_status)
		rtwdev->chip->ops->query_phy_status(rtwdev, phy_status, pkt_stat);

	rtw_rx_fill_rx_status(rtwdev, pkt_stat, hdr, rx_status);

	return 0;
}
EXPORT_SYMBOL(rtw_rx_query_rx_desc);
