export function formatINR(value, signed = false) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return '—'
  const num = Number(value)
  const abs = Math.abs(num).toLocaleString('en-IN', {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })
  if (num < 0) return `-₹${abs}`
  if (signed && num > 0) return `+₹${abs}`
  return `₹${abs}`
}

export function formatNum(value, decimals = 2) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return '—'
  return Number(value).toLocaleString('en-IN', {
    minimumFractionDigits: decimals,
    maximumFractionDigits: decimals,
  })
}

export function estimateFnoCharges(entry, exitPx, qty) {
  const buyVal = entry * qty
  const sellVal = exitPx * qty
  const brok = 40.0
  const stt = sellVal * 0.001
  const exch = (buyVal + sellVal) * 0.0003503
  const sebi = (buyVal + sellVal) * 0.000001
  const stamp = buyVal * 0.00003
  const gst = (brok + exch + sebi) * 0.18
  return Number((brok + stt + exch + sebi + stamp + gst).toFixed(2))
}

export function estimateEquityCharges(entry, exitPx, qty) {
  const buyVal = entry * qty
  const sellVal = exitPx * qty
  const brok = 40.0
  const stt = sellVal * 0.00025
  const exch = (buyVal + sellVal) * 0.0000335
  const sebi = (buyVal + sellVal) * 0.000001
  const stamp = buyVal * 0.00015
  const gst = (brok + exch + sebi) * 0.18
  return Number((brok + stt + exch + sebi + stamp + gst).toFixed(2))
}

export function formatISTTime(unixSec) {
  const d = new Date(unixSec * 1000)
  return d.toLocaleTimeString('en-IN', {
    timeZone: 'Asia/Kolkata',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  })
}

export function formatISTDateTime(unixSec) {
  const d = new Date(unixSec * 1000)
  return d.toLocaleString('en-IN', {
    timeZone: 'Asia/Kolkata',
    day: '2-digit',
    month: 'short',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  })
}
