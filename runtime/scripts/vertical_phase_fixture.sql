-- Isolated PostgreSQL CI fixture. Never execute this file on a live database.
CREATE ROLE anon;
CREATE ROLE authenticated;
CREATE ROLE service_role;
CREATE SCHEMA sniper;
CREATE TABLE sniper.token_trades (
  id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, mint text NOT NULL,
  side text, price_sol numeric, sol_amount numeric, token_amount numeric,
  signature text, trader text, event_at timestamptz, received_at timestamptz
);
CREATE INDEX ON sniper.token_trades(mint,event_at DESC);
CREATE TABLE sniper.live_position_price_marks (mint text,price_sol numeric,observed_at timestamptz,PRIMARY KEY(mint,observed_at));
CREATE TABLE sniper.paper_price_marks (mint text,price_sol numeric,observed_at timestamptz);
CREATE TABLE sniper.launches (mint text PRIMARY KEY,creator text);
CREATE TABLE sniper.first_launch_buys (mint text PRIMARY KEY,event_at timestamptz,price_sol numeric,signature text,trader text,creator text);
CREATE TABLE sniper.positions (id uuid PRIMARY KEY,mint text,status text,quantity numeric,opened_at timestamptz,entry_price numeric);
CREATE TABLE sniper.live_orders (id uuid PRIMARY KEY,exit_reason text,side text,status text);
