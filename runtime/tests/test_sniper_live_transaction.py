import unittest
from decimal import Decimal

from solders.pubkey import Pubkey

from sniper_live_transaction import (
    PUMP_BONDING_PROGRAM_ID,
    extract_live_fill,
)


WALLET = "11111111111111111111111111111111"
MINT = "5qErNMKHiYvixh69V1aw8Dazzg6bvUN41ojcozUppump"
TOKEN_ACCOUNT = "22222222222222222222222222222222"

OPENAI_MINT = "PreweJYECqtQwBtpxHL171nL2K6umo692gTm7Q3rpgF"
PUMP_AMM = "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA"
RAYDIUM_CPMM = "CPMMoo8L3F4NbTegBCKVNunggL7H1ZpdTHKxQB5qKP1C"
RAYDIUM_SWAP_BASE_INPUT = bytes.fromhex("8fbe5adac41e33de")
TOKEN_2022 = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
TOKEN_CLASSIC = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"


def base58_encode(raw):
    alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    number = int.from_bytes(raw, "big")
    encoded = ""
    while number:
        number, remainder = divmod(number, 58)
        encoded = alphabet[remainder] + encoded
    leading_zeroes = len(raw) - len(raw.lstrip(b"\x00"))
    return ("1" * leading_zeroes) + (encoded or ("" if leading_zeroes else "1"))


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


def make_pump_amm_token_quote_tx(
    *, quote_mint=OPENAI_MINT, quote_decimals=9, net_amount=28871,
    gross_amount=29237, token_program=TOKEN_2022, transfer_fee=366,
    transfer_kind="checked", sold_amount_raw=1000, sold_decimals=0,
):
    tx = make_tx(side="sell")
    tx["transaction"]["message"]["accountKeys"] = [
        WALLET, TOKEN_ACCOUNT, "33333333333333333333333333333333",
        "44444444444444444444444444444444", quote_mint, PUMP_AMM, token_program, MINT,
    ]
    tx["transaction"]["message"]["instructions"] = [{
        "programIdIndex": 5,
        "accounts": [3, 0, 1, 2, 4, 6, 7],
        "data": "9Zq9ZwMbe2bwmBV365bGPjEtGoVkpyc3H",
    }]
    tx["meta"]["preBalances"] = [8_997_955_000, 2_039_280, 0, 0, 0, 0, 0, 0]
    tx["meta"]["postBalances"] = [8_997_948_774, 0, 0, 0, 0, 0, 0, 0]
    sold_ui = str(Decimal(sold_amount_raw) / (Decimal(10) ** sold_decimals))
    tx["meta"]["preTokenBalances"] = [{
        "accountIndex": 1, "mint": MINT, "owner": WALLET,
        "uiTokenAmount": {"amount": str(sold_amount_raw), "decimals": sold_decimals, "uiAmountString": sold_ui},
    }]
    net_ui = str(Decimal(net_amount) / (Decimal(10) ** quote_decimals))
    tx["meta"]["postTokenBalances"] = [{
        "accountIndex": 2, "mint": quote_mint, "owner": WALLET,
        "uiTokenAmount": {"amount": str(net_amount), "decimals": quote_decimals, "uiAmountString": net_ui},
    }]
    if transfer_kind == "checked":
        raw_data = bytes([12]) + int(gross_amount).to_bytes(8, "little") + bytes([quote_decimals])
        accounts = [3, 4, 2, 0]
    elif transfer_kind == "checked_with_fee":
        raw_data = bytes([26, 1]) + int(gross_amount).to_bytes(8, "little") + bytes([quote_decimals]) + int(transfer_fee).to_bytes(8, "little")
        accounts = [3, 4, 2, 0]
    elif transfer_kind == "transfer":
        raw_data = bytes([3]) + int(gross_amount).to_bytes(8, "little")
        accounts = [3, 2, 0]
    else:
        raise AssertionError("unsupported transfer fixture")
    tx["meta"]["innerInstructions"] = [{
        "index": 0,
        "instructions": [{
            "programIdIndex": 6,
            "accounts": accounts,
            "data": base58_encode(raw_data),
        }],
    }]
    return tx


def make_raydium_cpmm_token_quote_tx(**kwargs):
    tx = make_pump_amm_token_quote_tx(**kwargs)
    # Same verified account relationships as the swap: sold mint and quote
    # mint are in the Raydium CPMM instruction; its inner token transfer sends
    # the quote output from a pool account to the wallet-owned quote account.
    tx["transaction"]["message"]["accountKeys"][5] = RAYDIUM_CPMM
    tx["transaction"]["message"]["instructions"][0]["data"] = base58_encode(
        RAYDIUM_SWAP_BASE_INPUT + bytes(8)
    )
    return tx



def make_pump_bonding_v3_quote_tx(*, quote_mint=OPENAI_MINT, quote_decimals=8,
                                  quote_program=TOKEN_2022, net_raw=71626, gross_raw=71807):
    # Anonymized account layout from a real bonding-curve sell_v3. The
    # quote account already exists, and a later fee transfer reduces its
    # final wallet credit; use pre/post net amounts, not the gross transfer.
    tx = make_tx(side="sell")
    curve = "curve"
    keys = [WALLET, MINT, quote_mint, TOKEN_2022, quote_program, curve,
            "base_vault", "quote_vault", TOKEN_ACCOUNT, "wallet_quote", "global",
            "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"]
    tx["transaction"]["message"]["accountKeys"] = keys
    tx["transaction"]["message"]["instructions"] = [{
        "programIdIndex": 11, "accounts": [10,1,2,3,4,5,6,7,0,8,9],
        "data": base58_encode(bytes.fromhex("1c92de7726c469d5") + bytes(16)),
    }]
    def entry(index, mint, owner, raw, decimals):
        return {"accountIndex": index, "mint": mint, "owner": owner,
                "uiTokenAmount": {"amount": str(raw), "decimals": decimals,
                                  "uiAmountString": str(Decimal(raw) / (Decimal(10) ** decimals))}}
    tx["meta"]["preTokenBalances"] = [
        entry(8, MINT, WALLET, 1000000000, 6), entry(9, quote_mint, WALLET, 1, quote_decimals),
        entry(6, MINT, curve, 100000000000, 6), entry(7, quote_mint, curve, 100000000, quote_decimals)]
    tx["meta"]["postTokenBalances"] = [
        entry(8, MINT, WALLET, 0, 6), entry(9, quote_mint, WALLET, 1+net_raw, quote_decimals),
        entry(6, MINT, curve, 101000000000, 6), entry(7, quote_mint, curve, 100000000-gross_raw, quote_decimals)]
    tx["meta"]["preBalances"] = [10000000] + [0] * (len(keys)-1)
    tx["meta"]["postBalances"] = [9311625] + [0] * (len(keys)-1)
    tx["meta"]["fee"] = 6000
    def transfer(program, accounts, amount, decimals):
        return {"programIdIndex":program, "accounts":accounts,
                "data":base58_encode(bytes([12]) + amount.to_bytes(8,"little") + bytes([decimals]))}
    tx["meta"]["innerInstructions"] = [{"index":0, "instructions":[
        transfer(3,[8,1,6,0],1000000000,6),
        transfer(4,[7,2,9,5],gross_raw,quote_decimals)]}]
    return tx


class LiveTransactionFillTests(unittest.TestCase):
    def _with_pump_pda(self, tx, *, before, after):
        address, _ = Pubkey.find_program_address(
            [b"user_volume_accumulator", bytes(Pubkey.from_string(WALLET))],
            Pubkey.from_string(PUMP_BONDING_PROGRAM_ID),
        )
        tx["transaction"]["message"]["accountKeys"].append(str(address))
        tx["meta"]["preBalances"].append(before)
        tx["meta"]["postBalances"].append(after)
        return tx

    def test_block0_classification_requires_exact_creation_slot(self):
        tx = make_tx(side="buy")
        fill = extract_live_fill(tx, wallet_public_key=WALLET, mint=MINT, side="buy", creation_slot=tx["slot"])
        self.assertIsNotNone(fill)
        self.assertTrue(fill["block0Applicable"])
        self.assertEqual(fill["block0FeeSol"], None)
        self.assertEqual(fill["block0FeeStatus"], "included_in_confirmed_trade_cost_not_separately_decoded")

    def test_block0_classification_is_false_for_later_slot(self):
        tx = make_tx(side="buy")
        fill = extract_live_fill(tx, wallet_public_key=WALLET, mint=MINT, side="buy", creation_slot=tx["slot"] - 1)
        self.assertIsNotNone(fill)
        self.assertFalse(fill["block0Applicable"])
        self.assertEqual(fill["block0FeeStatus"], "not_applicable")

    def test_buy_excludes_new_pump_pda_rent_and_reports_locked_balance(self):
        rent = 682_375
        tx = make_tx(side="buy")
        tx["meta"]["postBalances"][0] -= rent
        tx = self._with_pump_pda(tx, before=0, after=rent)

        fill = extract_live_fill(tx, wallet_public_key=WALLET, mint=MINT, side="buy")

        self.assertIsNotNone(fill)
        self.assertEqual(fill["solAmount"], "1")
        self.assertEqual(fill["pumpPdaRentDeltaLamports"], rent)
        self.assertEqual(fill["pumpPdaRentDeltaSol"], "0.000682375")
        self.assertEqual(fill["pumpPdaRentLockedLamports"], rent)

    def test_sell_does_not_count_existing_pda_rent_as_proceeds(self):
        rent = 682_375
        tx = self._with_pump_pda(make_tx(side="sell"), before=rent, after=rent)

        fill = extract_live_fill(tx, wallet_public_key=WALLET, mint=MINT, side="sell")

        self.assertIsNotNone(fill)
        self.assertEqual(fill["solAmount"], "1")
        self.assertEqual(fill["pumpPdaRentDeltaLamports"], 0)
        self.assertEqual(fill["pumpPdaRentLockedLamports"], rent)

    def test_reusing_pda_on_buy_does_not_add_rent_to_trade_cost(self):
        rent = 682_375
        tx = self._with_pump_pda(make_tx(side="buy"), before=rent, after=rent)

        fill = extract_live_fill(tx, wallet_public_key=WALLET, mint=MINT, side="buy")

        self.assertIsNotNone(fill)
        self.assertEqual(fill["solAmount"], "1")
        self.assertEqual(fill["pumpPdaRentDeltaLamports"], 0)
        self.assertEqual(fill["pumpPdaRentLockedLamports"], rent)

    def test_closing_pda_removes_refunded_rent_from_sell_proceeds(self):
        rent = 682_375
        tx = make_tx(side="sell")
        tx["meta"]["postBalances"][0] += rent
        tx = self._with_pump_pda(tx, before=rent, after=0)

        fill = extract_live_fill(tx, wallet_public_key=WALLET, mint=MINT, side="sell")

        self.assertIsNotNone(fill)
        self.assertEqual(fill["solAmount"], "1")
        self.assertEqual(fill["pumpPdaRentDeltaLamports"], -rent)
        self.assertEqual(fill["pumpPdaRentDeltaSol"], "-0.000682375")
        self.assertEqual(fill["pumpPdaRentLockedLamports"], 0)

    def test_transaction_without_pda_keeps_existing_fill_accounting(self):
        fill = extract_live_fill(make_tx(side="buy"), wallet_public_key=WALLET, mint=MINT, side="buy")

        self.assertIsNotNone(fill)
        self.assertEqual(fill["solAmount"], "1")
        self.assertEqual(fill["pumpPdaRentDeltaLamports"], 0)
        self.assertIsNone(fill["pumpPdaRentLockedLamports"])

    def test_bonding_sell_v3_arbitrary_token_2022_quote_net_credit(self):
        fill = extract_live_fill(make_pump_bonding_v3_quote_tx(), wallet_public_key=WALLET, mint=MINT, side="sell")
        self.assertIsNotNone(fill)
        self.assertEqual(fill["tokenAmount"], "1000")
        self.assertEqual(fill["quoteMint"], OPENAI_MINT)
        self.assertEqual(fill["quoteAmount"], "0.00071626")
        self.assertEqual(fill["quoteDecimals"], 8)
        self.assertEqual(fill["solAmount"], "0")

    def test_bonding_sell_v3_classic_usdc_quote(self):
        usdc = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
        tx = make_pump_bonding_v3_quote_tx(quote_mint=usdc, quote_decimals=6,
                                           quote_program=TOKEN_CLASSIC, net_raw=105568, gross_raw=105835)
        fill = extract_live_fill(tx, wallet_public_key=WALLET, mint=MINT, side="sell")
        self.assertEqual(fill["quoteMint"], usdc)
        self.assertEqual(fill["quoteAmount"], "0.105568")
        self.assertEqual(fill["quoteDecimals"], 6)

    def test_bonding_rejects_unrelated_quote_transfer_and_missing_sell_leg(self):
        for change in ("wrong_source", "wrong_vault_owner", "missing_sell", "insufficient_quote", "wrong_program"):
            with self.subTest(change=change):
                tx = make_pump_bonding_v3_quote_tx()
                legs = tx["meta"]["innerInstructions"][0]["instructions"]
                if change == "wrong_source":
                    legs[1]["accounts"][0] = 6
                elif change == "wrong_vault_owner":
                    for e in tx["meta"]["preTokenBalances"] + tx["meta"]["postTokenBalances"]:
                        if e["accountIndex"] == 7:
                            e["owner"] = "unrelated"
                elif change == "missing_sell":
                    legs.pop(0)
                elif change == "insufficient_quote":
                    legs[1]["data"] = base58_encode(bytes([12]) + (100).to_bytes(8,"little") + bytes([8]))
                else:
                    tx["transaction"]["message"]["instructions"][0]["programIdIndex"] = 3
                self.assertIsNone(extract_live_fill(tx, wallet_public_key=WALLET, mint=MINT, side="sell"))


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

    def test_sell_fill_records_usdc_quote_proceeds_only_with_swap_transfer_proof(self):
        tx = make_pump_amm_token_quote_tx(
            quote_mint="EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
            quote_decimals=6, net_amount=121571, gross_amount=121877,
            token_program=TOKEN_CLASSIC, transfer_kind="transfer",
            sold_amount_raw=24555125, sold_decimals=6,
        )
        fill = extract_live_fill(tx, wallet_public_key=WALLET, mint=MINT, side="sell")
        self.assertIsNotNone(fill)
        self.assertEqual(fill["tokenAmount"], "24.555125")
        self.assertEqual(fill["solAmount"], "0")
        self.assertEqual(fill["priceSol"], "0")
        self.assertEqual(fill["quoteMint"], "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v")
        self.assertEqual(fill["quoteAmount"], "0.121571")
        self.assertEqual(fill["quoteDecimals"], 6)

    def test_sell_fill_records_usdc_quote_proceeds_from_raydium_cpmm_swap(self):
        tx = make_raydium_cpmm_token_quote_tx(
            quote_mint="EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
            quote_decimals=6, net_amount=116810, gross_amount=116810,
            token_program=TOKEN_CLASSIC, transfer_kind="transfer",
            sold_amount_raw=464551154, sold_decimals=6,
        )
        fill = extract_live_fill(tx, wallet_public_key=WALLET, mint=MINT, side="sell")
        self.assertIsNotNone(fill)
        self.assertEqual(fill["tokenAmount"], "464.551154")
        self.assertEqual(fill["solAmount"], "0")
        self.assertEqual(fill["quoteMint"], "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v")
        self.assertEqual(fill["quoteAmount"], "0.11681")
        self.assertEqual(fill["quoteDecimals"], 6)

    def test_sell_rejects_raydium_cpmm_quote_transfer_without_swap_base_input_discriminator(self):
        tx = make_raydium_cpmm_token_quote_tx()
        tx["transaction"]["message"]["instructions"][0]["data"] = base58_encode(bytes(16))
        self.assertIsNone(extract_live_fill(tx, wallet_public_key=WALLET, mint=MINT, side="sell"))

    def test_sell_accepts_nonstable_quote_only_when_pump_amm_transfers_it_to_wallet(self):
        tx = make_pump_amm_token_quote_tx(sold_amount_raw=932161902, sold_decimals=6)
        fill = extract_live_fill(tx, wallet_public_key=WALLET, mint=MINT, side="sell")
        self.assertIsNotNone(fill)
        self.assertEqual(fill["tokenAmount"], "932.161902")
        self.assertEqual(fill["solAmount"], "0")
        self.assertEqual(fill["quoteMint"], OPENAI_MINT)
        self.assertEqual(fill["quoteAmount"], "0.000028871")
        self.assertEqual(fill["quoteDecimals"], 9)

    def test_sell_rejects_token_transfer_under_non_sell_pump_amm_instruction(self):
        tx = make_pump_amm_token_quote_tx()
        tx["transaction"]["message"]["instructions"][0]["data"] = "1"
        self.assertIsNone(extract_live_fill(tx, wallet_public_key=WALLET, mint=MINT, side="sell"))

    def test_sell_rejects_quote_transfer_from_pump_sell_of_another_mint(self):
        tx = make_pump_amm_token_quote_tx()
        tx["transaction"]["message"]["instructions"][0]["accounts"].remove(7)
        self.assertIsNone(extract_live_fill(tx, wallet_public_key=WALLET, mint=MINT, side="sell"))

    def test_sell_rejects_nonstable_quote_if_transfer_source_is_not_in_swap_accounts(self):
        tx = make_pump_amm_token_quote_tx()
        tx["transaction"]["message"]["instructions"][0]["accounts"].remove(3)
        self.assertIsNone(extract_live_fill(tx, wallet_public_key=WALLET, mint=MINT, side="sell"))

    def test_sell_rejects_nonstable_quote_if_gross_swap_transfer_does_not_cover_wallet_delta(self):
        tx = make_pump_amm_token_quote_tx()
        # The transaction only transfers 0.000010000 OPENAI, but the wallet
        # balance delta claims 0.000028871; an incomplete pool transfer is rejected.
        transfer_data = base58_encode(bytes([26, 1]) + (10000).to_bytes(8, "little") + bytes([9]) + (0).to_bytes(8, "little"))
        tx["meta"]["innerInstructions"][0]["instructions"][0]["data"] = transfer_data
        self.assertIsNone(extract_live_fill(tx, wallet_public_key=WALLET, mint=MINT, side="sell"))

    def test_sell_rejects_stablecoin_delta_without_swap_transfer_proof(self):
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

    def test_pre_launch_block0_transfer_is_included_in_confirmed_sol_cost(self):
        tx = make_tx(side="buy")
        # Model an additional 0.01 SOL protocol transfer in the same confirmed
        # transaction (e.g. Block0 surcharge). It is reflected in the wallet's
        # actual lamport delta, not added later from a guessed percentage.
        tx["meta"]["postBalances"][0] -= 10_000_000
        fill = extract_live_fill(
            tx, wallet_public_key=WALLET, mint=MINT, side="buy", creation_slot=123,
        )
        self.assertIsNotNone(fill)
        self.assertTrue(fill["block0Applicable"])
        self.assertEqual(Decimal(fill["solAmount"]), Decimal("1.01"))
        self.assertEqual(fill["block0FeeSol"], None)
        self.assertEqual(
            fill["block0FeeStatus"],
            "included_in_confirmed_trade_cost_not_separately_decoded",
        )

    def test_pre_launch_block0_is_identified_from_confirmed_slot(self):
        tx = make_tx(side="buy")
        fill = extract_live_fill(
            tx, wallet_public_key=WALLET, mint=MINT, side="buy", creation_slot=123,
        )
        self.assertIsNotNone(fill)
        self.assertTrue(fill["block0Applicable"])
        self.assertEqual(fill["creationSlot"], 123)
        self.assertEqual(fill["block0FeeSol"], None)
        self.assertEqual(
            fill["block0FeeStatus"],
            "included_in_confirmed_trade_cost_not_separately_decoded",
        )
        self.assertGreater(Decimal(fill["solAmount"]), Decimal("0"))

    def test_pre_launch_block0_not_applicable_after_creation_slot(self):
        tx = make_tx(side="buy")
        fill = extract_live_fill(
            tx, wallet_public_key=WALLET, mint=MINT, side="buy", creation_slot=122,
        )
        self.assertIsNotNone(fill)
        self.assertFalse(fill["block0Applicable"])
        self.assertEqual(fill["block0FeeSol"], None)
        self.assertEqual(fill["block0FeeStatus"], "not_applicable")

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
