# Manual managed-wallet withdrawals

> **Disabled by default:** the runtime requires `SNIPER_WALLET_WITHDRAWAL_ENABLED=true`
> before exposing or executing withdrawals. Keep it unset/false until the source wallet
> and destination wallet are independently verified. The current database migration
> configures `2W8h4sKW7CXc3E3ErfQmjMJD2G8Jxzfe9ZmtXqqQgDuA` as the source, while prior
> operator context identified that address as the intended receiving wallet. Do not
> enable this feature until that direction is resolved.

The withdrawal allow-list and reserve are stored in the Supabase table `sniper.wallet_withdrawal_config`; no FadeHost withdrawal environment variables are required. The active database row is provisioned by migration `20261217192348_sniper_wallet_withdrawal_database_config` with:

- Source managed wallet: `2W8h4sKW7CXc3E3ErfQmjMJD2G8Jxzfe9ZmtXqqQgDuA`
- Destination wallet: `6jsHhJk2vFGmRW5L12UQqBK9zgjewH8KRtqB7rogwX7u`
- SOL reserve: `10000000` lamports (0.01 SOL)
- Enabled: `true`

The config table has RLS enabled and no access for `anon` or `authenticated`. The `sniper_wallet_withdrawal_config_get(bigint)` RPC is executable only by `service_role` and returns configuration only when the authenticated Telegram account owns the active managed source wallet.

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
