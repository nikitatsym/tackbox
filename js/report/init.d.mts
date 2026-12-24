export interface BaseInitOptions {
  /** Empty or absent: no capture, log-only; the user lane still delivers. */
  dsn?: string | undefined
  release?: string | undefined
  environment?: string | undefined
  debug?: boolean | undefined
  /** Skip the WARN line an empty DSN logs. */
  silentMissing?: boolean | undefined
  /** Per-dedupKey capture rate window in ms; default 60000. */
  rateWindow?: number | undefined
  /** Default `flush` timeout in ms; default 2000. */
  flushTimeout?: number | undefined
  /** Send one `report.startup` healthcheck event and flush it in the background. */
  verify?: boolean | undefined
  /** Healthcheck flush timeout in ms; default 3000. */
  verifyTimeout?: number | undefined
}
