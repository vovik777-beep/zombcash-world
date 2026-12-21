import unittest

from sniper_live_transaction import extract_live_fill


WALLET = "11111111111111111111111111111111"
MINT = "5qErNMKHiYvixh69V1aw8Dazzg6bvUN41ojcozUppump"
TOKEN_ACCOUNT = "22222222222222222222222222222222"

OPENAI_MINT = "PreweJYECqtQwBtpxHL171nL2K6umo692gTm7Q3rpgF"
PUMP_AMM = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA"
TOKEN_2022 = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"


def base58_encode(raw):
    alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    number = int.from_bytes(raw, "big")
    encoded = ""
    while number:
        number, remainder = divmod(number, 58)
        encoded = alphabet[remainder] + encoded
    leading_zeroes = len(raw) - len(raw.lstrip(b"\\x00"))
    return ("1" * leading_zeroes) + (encoded or ("" if leading_zeroes else "1"))


def make_pump_amm_token_quote_tx():
    tx = make_tx(side="sell")
    tx["transaction"]["message"]["accountKeys"] = [
        WALLET, TOKEN_ACCOUNT, "33333333333333333333333333333333",
        "44444444444444444444444444444444", OPENAI_MINT, PUMP_AMM, TOKEN_2022,
    ]
    tx["transaction"]["message"]["instructions"] = [{
        "programIdIndex": 5,
        "accounts": [3, 0, 1, 2, 4, 6],
        "data": "1",
    }]
    tx["meta"]["preBalances"] = [8_997_955_000, 2_039_280, 0, 0, 0, 0, 0]
    tx["meta"]["postBalances"] = [8_997_948_774, 0, 0, 0, 0, 0, 0]
    tx["meta"]["preTokenBalances"] = [{
        "accountIndex": 1, "mint": MINT, "owner": WALLET,
        "uiTokenAmount": {"amount": "1000", "decimals": 0, "uiAmountString": "1000"},
    }]
    tx["meta"]["postTokenBalances"] = [{
        "accountIndex": 2, "mint": OPENAI_MINT, "owner": WALLET,
        "uiTokenAmount": {"amount": "28871", "decimals": 9, "uiAmountString": "0.000028871"},
    }]
    # Token-2022 TransferCheckedWithFee: opcode 26, sub-opcode 1,
    # gross amount 29237, decimals 9, transfer fee 366 raw units.
    transfer_data = base58_encode(bytes([26, 1]) + (29237).to_bytes(8, "little") + bytes([9]) + (366).to_bytes(8, "little"))
    tx["meta"]["innerInstructions"] = [{
        "index": 0,
        "instructions": [{
            "programIdIndex": 6,
            "accounts": [3, 4, 2, 0],
            "data": transfer_data,
        }],
    }]
    return tx



def make_tx(*, side="buy", token_amount="1000", fee=5000):
    if side == "buy":
        pre_wallet, post_wallet = 10_000_000_000, 8_997_955_720
        pre_token_lamports, post_token_lamports = 0, 2_039_280
        pre_token_amount, post_token_amount = None, token_amount
    else:
        pre_wallet, post_wallet = 8_997_955_000, 9_999_989_280
        pre_token_lamports, post_token_lamports = 2_039_280, 0
        pre_token_amount, post_token_amount = token_amount, None

    def token_entry(amount):
        if amount is None:
            return None
        return {
            "accountIndex": 1,
            "mint": MINT,
            "owner": WALLET,
            "uiTokenAmount": {"amount": str(int(float(amount))), "decimals": 0, "uiAmountString": str(amount)},
        }

    pre = [token_entry(pre_token_amount)] if pre_token_amount is not None else []
    post = [token_entry(post_token_amount)] if post_token_amount is not None else []
    return {
        "slot": 123,
        "blockTime": 1788976012,
        "transaction": {"message": {"accountKeys": [WALLET, TOKEN_ACCOUNT]}},
        "meta": {
            "err": None,
            "fee": fee,
            "preBalances": [pre_wallet, pre_token_lamports],
            "postBalances": [post_wallet, post_token_lamports],
            "preTokenBalances": pre,
            "postTokenBalances": post,
        },
    }


class LiveTransactionFillTests(unittest.TestCase):
    def test_buy_fill_removes_ata_rent_and_network_fee(self):
        fill = extract_live_fill(make_tx(side="buy"), wallet_public_key=WALLET, mint=MINT, side="buy")
        self.assertIsNotNone(fill)
        self.assertEqual(fill["tokenAmount"], "1000")
        self.assertAlmostEqual(float(fill["solAmount"]), 1.0)
        self.assertAlmostEqual(float(fill["priceSol"]), 0.001)
        self.assertEqual(fill["feeLamports"], 5000)

    def test_sell_fill_removes_closed_ata_rent_and_network_fee(self):
        fill = extract_live_fill(make_tx(side="sell"), wallet_public_key=WALLET, mint=MINT, side="sell")
        self.assertIsNotNone(fill)
        self.assertEqual(fill["tokenAmount"], "1000")
        self.assertAlmostEqual(float(fill["solAmount"]), 1.0)
        self.assertAlmostEqual(float(fill["priceSol"]), 0.001)

    def test_buy_fill_corrects_wrapped_sol_account_rent(self):
        tx = make_tx(side="buy")
        tx["transaction"]["message"]["accountKeys"].append("44444444444444444444444444444444")
        tx["meta"]["preBalances"].append(0)
        tx["meta"]["postBalances"][0] = 8_995_916_440
        tx["meta"]["postBalances"].append(1_002_039_280)
        tx["meta"]["postTokenBalances"].append({
            "accountIndex": 2,
            "mint": "So11111111111111111111111111111111111111112",
            "owner": WALLET,
            "uiTokenAmount": {"amount": "1000000000", "decimals": 9, "uiAmountString": "1"},
        })
        fill = extract_live_fill(tx, wallet_public_key=WALLET, mint=MINT, side="buy")
        self.assertIsNotNone(fill)
        self.assertAlmostEqual(float(fill["solAmount"]), 1.0)


    def test_sell_fill_uses_wrapped_sol_output_when_native_wallet_only_pays_fee(self):
        tx = make_tx(side="sell")
        tx["transaction"]["message"]["accountKeys"].append("44444444444444444444444444444444")
        tx["meta"]["preBalances"][1] = 0
        tx["meta"]["postBalances"][1] = 0
        tx["meta"]["preBalances"].append(0)
        tx["meta"]["postBalances"].append(1_000_000_000)
        tx["meta"]["preBalances"][0] = 8_997_955_000
        tx["meta"]["postBalances"][0] = 8_997_950_000
        tx["meta"]["postTokenBalances"].append({
            "accountIndex": 2,
            "mint": "So11111111111111111111111111111111111111112",
            "owner": WALLET,
            "uiTokenAmount": {"amount": "1000000000", "decimals": 9, "uiAmountString": "1"},
        })
        fill = extract_live_fill(tx, wallet_public_key=WALLET, mint=MINT, side="sell")
        self.assertIsNotNone(fill)
        self.assertEqual(fill["tokenAmount"], "1000")
        self.assertAlmostEqual(float(fill["solAmount"]), 1.0)

    def test_buy_fill_uses_wrapped_sol_spend_when_native_wallet_only_pays_fee(self):
        tx = make_tx(side="buy")
        tx["transaction"]["message"]["accountKeys"].append("44444444444444444444444444444444")
        tx["meta"]["preBalances"][1] = 0
        tx["meta"]["postBalances"][1] = 0
        tx["meta"]["preBalances"].append(1_000_000_000)
        tx["meta"]["postBalances"].append(0)
        tx["meta"]["preBalances"][0] = 10_000_000_000
        tx["meta"]["postBalances"][0] = 9_999_995_000
        tx["meta"]["preTokenBalances"].append({
            "accountIndex": 2,
            "mint": "So11111111111111111111111111111111111111112",
            "owner": WALLET,
            "uiTokenAmount": {"amount": "1000000000", "decimals": 9, "uiAmountString": "1"},
        })
        fill = extract_live_fill(tx, wallet_public_key=WALLET, mint=MINT, side="buy")
        self.assertIsNotNone(fill)
        self.assertEqual(fill["tokenAmount"], "1000")
        self.assertAlmostEqual(float(fill["solAmount"]), 1.0)


    def test_sell_fill_records_zero_proceeds_when_no_quote_asset_reaches_wallet(self):
        tx = make_tx(side="sell")
        tx["meta"]["preBalances"][0] = 8_997_955_000
        tx["meta"]["postBalances"][0] = 8_997_948_774
        tx["meta"]["preBalances"][1] = 0
        tx["meta"]["postBalances"][1] = 0
        fill = extract_live_fill(tx, wallet_public_key=WALLET, mint=MINT, side="sell")
        self.assertIsNotNone(fill)
        self.assertEqual(fill["tokenAmount"], "1000")
        self.assertEqual(fill["solAmount"], "0")
        self.assertEqual(fill["priceSol"], "0")

    def test_sell_fill_records_usdc_quote_proceeds_without_fabricating_sol_value(self):
        tx = make_tx(side="sell")
        tx["meta"]["preBalances"][0] = 8_997_955_000
        tx["meta"]["postBalances"][0] = 8_997_948_774
        tx["meta"]["preBalances"][1] = 0
        tx["meta"]["postBalances"][1] = 0
        tx["transaction"]["message"]["accountKeys"].append("44444444444444444444444444444444")
        tx["meta"]["preBalances"].append(0)
        tx["meta"]["postBalances"].append(0)
        tx["meta"]["postTokenBalances"].append({
            "accountIndex": 2,
            "mint": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
            "owner": WALLET,
            "uiTokenAmount": {"amount": "121571", "decimals": 6, "uiAmountString": "0.121571"},
        })
        fill = extract_live_fill(tx, wallet_public_key=WALLET, mint=MINT, side="sell")
        self.assertIsNotNone(fill)
        self.assertEqual(fill["tokenAmount"], "1000")
        self.assertEqual(fill["solAmount"], "0")
        self.assertEqual(fill["priceSol"], "0")
        self.assertEqual(fill["quoteMint"], "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v")
        self.assertEqual(fill["quoteAmount"], "0.121571")
        self.assertEqual(fill["quoteDecimals"], 6)

    def test_sell_accepts_nonstable_quote_only_when_pump_amm_transfers_it_to_wallet(self):
        tx = make_pump_amm_token_quote_tx()
        fill = extract_live_fill(tx, wallet_public_key=WALLET, mint=MINT, side="sell")
        self.assertIsNotNone(fill)
        self.assertEqual(fill["tokenAmount"], "1000")
        self.assertEqual(fill["solAmount"], "0")
        self.assertEqual(fill["quoteMint"], OPENAI_MINT)
        self.assertEqual(fill["quoteAmount"], "0.000028871")
        self.assertEqual(fill["quoteDecimals"], 9)

    def test_sell_rejects_nonstable_quote_if_transfer_source_is_not_in_swap_accounts(self):
        tx = make_pump_amm_token_quote_tx()
        tx["transaction"]["message"]["instructions"][0]["accounts"].remove(3)
        self.assertIsNone(extract_live_fill(tx, wallet_public_key=WALLET, mint=MINT, side="sell"))

    def test_sell_rejects_nonstable_quote_if_gross_swap_transfer_does_not_cover_wallet_delta(self):
        tx = make_pump_amm_token_quote_tx()
        # The transaction only transfers 0.000010000 OPENAI, but the wallet
        # balance delta claims 0.000028871; extra unrelated inflows are not attributed.
        transfer_data = base58_encode(bytes([26, 1]) + (10000).to_bytes(8, "little") + bytes([9]) + (0).to_bytes(8, "little"))
        tx["meta"]["innerInstructions"][0]["instructions"][0]["data"] = transfer_data
        self.assertIsNone(extract_live_fill(tx, wallet_public_key=WALLET, mint=MINT, side="sell"))

    def test_sell_with_unrecognized_quote_token_increase_stays_unreconciled(self):
        tx = make_tx(side="sell")
        tx["meta"]["preBalances"][0] = 8_997_955_000
        tx["meta"]["postBalances"][0] = 8_997_948_774
        tx["meta"]["preBalances"][1] = 0
        tx["meta"]["postBalances"][1] = 0
        tx["transaction"]["message"]["accountKeys"].append("44444444444444444444444444444444")
        tx["meta"]["preBalances"].append(0)
        tx["meta"]["postBalances"].append(0)
        tx["meta"]["postTokenBalances"].append({
            "accountIndex": 2,
            "mint": "So11111111111111111111111111111111111111113",
            "owner": WALLET,
            "uiTokenAmount": {"amount": "1000000", "decimals": 6, "uiAmountString": "1"},
        })
        self.assertIsNone(extract_live_fill(tx, wallet_public_key=WALLET, mint=MINT, side="sell"))

    def test_rejects_failed_transaction(self):
        tx = make_tx()
        tx["meta"]["err"] = {"InstructionError": [0, "Custom"]}
        self.assertIsNone(extract_live_fill(tx, wallet_public_key=WALLET, mint=MINT, side="buy"))

    def test_rejects_token_balance_owned_by_another_wallet(self):
        tx = make_tx()
        tx["meta"]["postTokenBalances"][0]["owner"] = "33333333333333333333333333333333"
        self.assertIsNone(extract_live_fill(tx, wallet_public_key=WALLET, mint=MINT, side="buy"))

    def test_rejects_side_that_does_not_match_token_delta(self):
        self.assertIsNone(extract_live_fill(make_tx(side="buy"), wallet_public_key=WALLET, mint=MINT, side="sell"))


if __name__ == "__main__":
    unittest.main()