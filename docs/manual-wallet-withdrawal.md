# Manual managed-wallet withdrawals

This feature is intentionally disabled until the deployment explicitly allow-lists
both the source managed wallet and the destination.

Configure these FadeHost application environment variables:

- `SNIPER_WITHDRAWAL_SOURCE_WALLET=2W8h4sKW7CXc3E3ErfQmjMJD2G8Jxzfe9ZmtXqqQgDuA`
- `SNIPER_WITHDRAWAL_DESTINATION=6jsHhJk2vFGmRW5L12UQqBK9zgjewH8KRtqB7rogwX7u`
- `SNIPER_WITHDRAWAL_SOL_RESERVE_LAMPORTS=10000000`

The API checks that the authenticated account owns the active managed wallet whose
public key exactly matches `SNIPER_WITHDRAWAL_SOURCE_WALLET`. No other managed wallet
can withdraw to the configured destination. Do not set these variables globally on
a shared deployment if the source wallet is not the intended account.

## Runtime safeguards

- Only a deliberate POST from the authenticated wallet UI can start a withdrawal.
- The destination is read from server configuration; the browser cannot override it.
- Live trading must be paused/disarmed, and pending live orders must be reconciled.
- SOL withdrawal is blocked while any Live position remains open. The transfer leaves
  the configured SOL reserve plus the estimated network fee.
- Token withdrawal transfers the confirmed balance for one mint, supports SPL Token
  and Token-2022 basic TransferChecked accounts, and leaves the SOL reserve plus a
  conservative rent buffer. Token extensions that require extra transfer accounts
  are rejected by simulation rather than bypassed.
- One active withdrawal per wallet is enforced in Postgres. Unknown broadcast outcomes
  remain locked until reconciled; do not retry an unknown request.
- The API never returns or logs the Vault secret key.
- The feature does not automatically sell, sweep, or transfer assets at worker startup.

## Parked-token sales

The existing per-position `SELL` action remains unchanged. The wallet UI also offers
a sequential `SELL ALL PARKED` action. It includes only positions whose ledger status
is `parked`, processes one position at a time, and stops on the first failed or
unconfirmed result. Open positions are not included.
