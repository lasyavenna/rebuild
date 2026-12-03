import { useEffect, useState } from 'react'

export default function ConnectionStatus() {
  const [label, setLabel] = useState('Checking connection…')

  useEffect(() => {
    const controller = new AbortController()
    let disposed = false
    const timeout = window.setTimeout(() => controller.abort(), 8000)

    async function check() {
      try {
        const response = await fetch('/api/health', {
          signal: controller.signal,
        })
        if (!response.ok) throw new Error('API unavailable')
        const health = await response.json()
        if (health.status !== 'ok') throw new Error('Unexpected response')
        const mode = health.integrations?.creao?.mode
        if (!disposed) setLabel(
          mode === 'mock'
            ? 'Connected · Simulated analysis'
            : mode === 'live'
              ? 'Connected · Live analysis'
              : 'Connected · Analysis mode unknown'
        )
      } catch {
        if (!disposed) setLabel('Connection unavailable · Sample available')
      } finally {
        window.clearTimeout(timeout)
      }
    }

    void check()
    return () => {
      disposed = true
      window.clearTimeout(timeout)
      controller.abort()
    }
  }, [])

  return <span className="prototype" role="status">{label}</span>
}
