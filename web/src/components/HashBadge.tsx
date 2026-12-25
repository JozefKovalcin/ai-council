import { useEffect, useRef, useState } from 'react'
import { CheckIcon, CopyIcon } from './icons'

export function HashBadge({ value, prefix, length = 12 }: {
  value: string
  prefix?: string
  length?: number
}) {
  const [copied, setCopied] = useState(false)
  const timer = useRef<number | undefined>(undefined)

  useEffect(() => () => window.clearTimeout(timer.current), [])

  async function copy() {
    try {
      await navigator.clipboard.writeText(value)
      setCopied(true)
      window.clearTimeout(timer.current)
      timer.current = window.setTimeout(() => setCopied(false), 1500)
    } catch {
      setCopied(false)
    }
  }

  const short = value.length > length ? `${value.slice(0, length)}…` : value

  return (
    <span className="hash-badge">
      {prefix && <span className="hash-prefix">{prefix}</span>}
      <code className="hash-value" title={value}>{short}</code>
      <button
        type="button"
        className="hash-copy-btn"
        aria-label={copied ? 'Hash copied' : 'Copy full hash'}
        title={copied ? 'Copied' : 'Copy full hash'}
        onClick={() => void copy()}
      >
        {copied ? <CheckIcon /> : <CopyIcon />}
      </button>
    </span>
  )
}
