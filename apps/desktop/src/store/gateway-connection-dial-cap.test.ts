// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

// One saved connection can carry dozens of profile scopes, and over SSH each scope's dial is its
// own login, capability probe and gateway attach on the same host. Background callers (the bot
// relay's roster sync, the reconnect ladder) used to start every one of them in the same tick.
// The cap keeps a few in flight per connection; the rest follow on the ladder as slots free up.

const gatewayMocks = vi.hoisted(() => ({
  connect: vi.fn(async (_wsUrl: string): Promise<void> => undefined)
}))

vi.mock('@/hermes', () => ({
  setApiRequestConnection: vi.fn(),
  HermesGateway: class {
    connectionState = 'closed'
    connect = async (wsUrl: string): Promise<void> => {
      await gatewayMocks.connect(wsUrl)
      this.connectionState = 'open'
    }
    close = (): void => {
      this.connectionState = 'closed'
    }
    request = async (): Promise<unknown> => ({})
    onEvent = vi.fn(() => () => {})
    onState = vi.fn(() => () => {})
  }
}))
vi.mock('@/store/session', () => ({ setConnection: vi.fn(), setGatewayState: vi.fn() }))
vi.mock('@/store/notify-baseline', () => ({ markNativeNotifyBaseline: vi.fn() }))

const {
  closeSecondaryGateways,
  configureGatewayRegistry,
  reconnectSecondaryGateways,
  requestGatewayForAgent,
  retainGatewayForRelay,
  setPrimaryGateway
} = await import('./gateway')

const { CONNECTION_BACKGROUND_DIAL_LIMIT } = await import('./gateway-dial-failures')

const PROFILES = Array.from({ length: 75 }, (_, index) => `bot-${index}`)

interface Dial {
  connectionId: string
  profile: string
  settle: () => void
}

let dials: Dial[] = []
let seen: Dial[] = []
let holdDials = true

function connectionFor(profile: string) {
  return {
    authMode: 'token',
    baseUrl: 'https://fleet.invalid',
    mode: 'remote',
    profile,
    token: 'fake-test-token',
    wsUrl: `wss://fleet.invalid/api/ws?profile=${profile}`
  }
}

function installDesktop(): void {
  ;(window as unknown as { hermesDesktop: unknown }).hermesDesktop = {
    getConnection: vi.fn(async (profile: string) => connectionFor(profile)),
    getConnectionFor: vi.fn(
      ({ connectionId, profile }: { connectionId: string; profile: string }) =>
        new Promise(resolve => {
          const settle = () => resolve(connectionFor(profile))

          dials.push({ connectionId, profile, settle })

          if (!holdDials) {
            settle()
          }
        })
    )
  }
}

const dialed = (connectionId: string) =>
  [...seen, ...dials].filter(dial => dial.connectionId === connectionId).map(dial => dial.profile)

/** Every profile of *connectionId* asks at once, the way a roster sync does. */
function requestAll(connectionId: string, results: Map<string, 'failed' | 'served'>): Promise<void>[] {
  return PROFILES.map(profile =>
    requestGatewayForAgent(connectionId, profile, 'bot_relay.roster.sync', { agents: [] }).then(
      () => void results.set(profile, 'served'),
      () => void results.set(profile, 'failed')
    )
  )
}

beforeEach(() => {
  vi.useFakeTimers()
  dials = []
  seen = []
  holdDials = true
  configureGatewayRegistry({ onEvent: vi.fn() })
  setPrimaryGateway({ connectionState: 'open' } as never, 'default')
  installDesktop()
})

afterEach(() => {
  closeSecondaryGateways()
  vi.clearAllMocks()
  vi.useRealTimers()
  delete (window as unknown as { hermesDesktop?: unknown }).hermesDesktop
})

/** Answer the dials in flight, round by round, until none is left. Returns the most seen at once. */
async function answerAll(): Promise<number> {
  let peak = 0

  for (let round = 0; round < 400 && dials.length > 0; round += 1) {
    const open = dials.splice(0)

    peak = Math.max(peak, open.length)
    seen.push(...open)
    open.forEach(dial => dial.settle())
    await vi.advanceTimersByTimeAsync(50)
  }

  return peak
}

describe('per-connection background dial cap', () => {
  it('a 75-profile roster tick dials a few at a time and still serves every profile once', async () => {
    const results = new Map<string, 'failed' | 'served'>()
    const tick = Promise.all(requestAll('fleet', results))

    await vi.advanceTimersByTimeAsync(0)
    expect(dialed('fleet')).toHaveLength(CONNECTION_BACKGROUND_DIAL_LIMIT)
    // The rest are waiting their turn, not refused.
    expect(results.size).toBe(0)

    expect(await answerAll()).toBeLessThanOrEqual(CONNECTION_BACKGROUND_DIAL_LIMIT)
    await tick

    expect([...results.values()].filter(result => result === 'served')).toHaveLength(PROFILES.length)
    // One dial per profile: nobody was dialed twice to get there.
    expect(seen).toHaveLength(PROFILES.length)
    expect(new Set(seen.map(dial => dial.profile)).size).toBe(PROFILES.length)
  })

  it("the user's own open dials at once while the connection is saturated", async () => {
    void requestAll('fleet', new Map())
    await vi.advanceTimersByTimeAsync(0)
    expect(dialed('fleet')).toHaveLength(CONNECTION_BACKGROUND_DIAL_LIMIT)

    const waiting = PROFILES[PROFILES.length - 1]

    expect(dialed('fleet')).not.toContain(waiting)
    void requestGatewayForAgent('fleet', waiting, 'session.resume', {}, undefined, undefined, {
      spawnPriority: 'foreground'
    }).catch(() => undefined)
    await vi.advanceTimersByTimeAsync(0)

    expect(dialed('fleet').filter(profile => profile === waiting)).toHaveLength(1)
    await answerAll()
  })

  it('another saved connection is not held back by a saturated one', async () => {
    void requestAll('fleet', new Map())
    await vi.advanceTimersByTimeAsync(0)

    void requestGatewayForAgent('other-host', 'bot-0', 'bot_relay.roster.sync', { agents: [] }).catch(() => undefined)
    await vi.advanceTimersByTimeAsync(0)

    expect(dialed('other-host')).toEqual(['bot-0'])
    await answerAll()
  })

  it('a host that refuses its first dials is not then dialed by every profile still waiting', async () => {
    ;(window as unknown as { hermesDesktop: { getConnectionFor: unknown } }).hermesDesktop.getConnectionFor = vi.fn(
      ({ connectionId, profile }: { connectionId: string; profile: string }) =>
        new Promise((_, reject) => {
          dials.push({ connectionId, profile, settle: () => reject(new Error('host is overloaded')) })
        })
    )

    const results = new Map<string, 'failed' | 'served'>()
    const tick = Promise.all(requestAll('fleet', results))

    await vi.advanceTimersByTimeAsync(0)
    dials.splice(0).forEach(dial => {
      seen.push(dial)
      dial.settle()
    })
    await vi.advanceTimersByTimeAsync(0)
    await tick

    expect([...results.values()].filter(result => result === 'failed')).toHaveLength(PROFILES.length)
    // The cooldown the first refusals opened turned the waiting callers away without a dial each.
    expect(dialed('fleet').length).toBeLessThanOrEqual(CONNECTION_BACKGROUND_DIAL_LIMIT * 2)
  })

  it('a focus or wake nudge redials relay-pinned routes a few at a time, not all at once', async () => {
    const releases = PROFILES.map(profile => retainGatewayForRelay('fleet', profile))

    reconnectSecondaryGateways()
    await vi.advanceTimersByTimeAsync(0)
    expect(dialed('fleet')).toHaveLength(CONNECTION_BACKGROUND_DIAL_LIMIT)

    let peak = dials.length

    // The ladder brings the rest up as the host answers; every route still gets its socket.
    for (let round = 0; round < 2_000 && new Set(dialed('fleet')).size < PROFILES.length; round += 1) {
      peak = Math.max(peak, dials.length)
      dials.splice(0).forEach(dial => {
        seen.push(dial)
        dial.settle()
      })
      await vi.advanceTimersByTimeAsync(1_000)
    }

    expect(new Set(dialed('fleet')).size).toBe(PROFILES.length)
    expect(peak).toBeLessThanOrEqual(CONNECTION_BACKGROUND_DIAL_LIMIT)
    await answerAll()

    releases.forEach(release => release())
  })

  it('relay-pinned routes keep their sockets: the next roster tick dials nothing', async () => {
    const releases = PROFILES.map(profile => retainGatewayForRelay('fleet', profile))
    const first = Promise.all(requestAll('fleet', new Map()))

    await vi.advanceTimersByTimeAsync(0)
    expect(await answerAll()).toBeLessThanOrEqual(CONNECTION_BACKGROUND_DIAL_LIMIT)
    await first
    expect(seen).toHaveLength(PROFILES.length)

    const second = new Map<string, 'failed' | 'served'>()

    await Promise.all(requestAll('fleet', second))
    expect([...second.values()].filter(result => result === 'served')).toHaveLength(PROFILES.length)
    expect(dials).toHaveLength(0)

    releases.forEach(release => release())
  })
})
