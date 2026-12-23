/**
 * The `first_run_cards` preview on a new chat's start screen: three cards and
 * "Show more ideas" in place of the grid of four to six. Off (the default) is
 * covered by WelcomeView.test.tsx and WelcomeView.cov80.test.tsx.
 */
import { describe, it, expect, vi, beforeEach, afterEach, onTestFinished } from 'vitest'
import { screen, fireEvent, waitFor, act } from '@testing-library/react'
import { renderWithProviders } from './helpers'
import WelcomeView from '../components/WelcomeView'
import { api } from '../api/client'
import { i18nT } from '../i18n/t'
import { PREVIEW_FIRST_RUN_CARDS } from '../utils/previewFlags'

// How many features the Explore read reports untried; 0 draws no Try today entry.
const tryToday = vi.hoisted(() => ({ count: 0 }))
vi.mock('../components/milestones/useMilestones', async orig => ({ ...await orig<object>(), useTryTodayCount: () => tryToday.count }))

const FIRST_RUN = ['first_run_code', 'first_run_schedule', 'first_run_bot']
const MORE = ['suggestion_write_design_doc', 'more_idea_compare_tools', 'more_idea_summarize_document']
const text = (key: string) => i18nT(`components.welcomeView.${key}`)
/** The cards on screen, in order; the "Show more ideas" button carries no kind. */
const cardNames = () => screen.getAllByRole('button').filter(b => b.hasAttribute('data-kind')).map(b => b.textContent)
const moreButton = () => screen.queryByRole('button', { name: text('show_more_ideas') })
const serve = (list: string[]) =>
  vi.spyOn(api, 'suggestions').mockResolvedValue({ suggestions: list, generated_at: 1, stale: false })

describe('WelcomeView with the first_run_cards preview on', () => {
  beforeEach(() => { localStorage.setItem(PREVIEW_FIRST_RUN_CARDS, '1') })
  afterEach(() => {
    localStorage.removeItem(PREVIEW_FIRST_RUN_CARDS)
    vi.restoreAllMocks()
  })

  it('shows the three first-run cards, each with its own tint, when Crew has no suggestions', async () => {
    serve([])
    const { queryClient } = renderWithProviders(<WelcomeView setInput={vi.fn()} />)
    await waitFor(() => expect(queryClient.getQueryState(['suggestions'])?.status).toBe('success'))
    expect(cardNames()).toEqual(FIRST_RUN.map(text))
    const tiles = screen.getAllByRole('button').slice(0, 3).map(b => b.querySelector('span')!.className)
    expect(tiles[0]).toContain('text-accent')
    expect(tiles[1]).toContain('text-warn-text')
    expect(tiles[2]).toContain('text-info-text')
    expect(screen.getByTestId('crew-member-mark')).toBeInTheDocument()
  })

  it('"Show more ideas" adds three cards below, moves focus to the first, and a new chat starts with three again', async () => {
    serve([])
    const setInput = vi.fn()
    const onSend = vi.fn()
    const { rerender } = renderWithProviders(<WelcomeView setInput={setInput} onSend={onSend} chatKey="chat-a" />)
    const topGrid = (await screen.findByRole('button', { name: text(FIRST_RUN[0]) })).closest('.grid')!
    fireEvent.click(moreButton()!)
    expect(cardNames()).toEqual([...FIRST_RUN, ...MORE].map(text))
    expect(moreButton()).toBeNull()
    const firstAdded = screen.getByRole('button', { name: text(MORE[0]) })
    expect(firstAdded).toHaveFocus()
    // The second click of a double click on the button lands on a card it added: nothing is sent.
    fireEvent.click(firstAdded, { detail: 2 })
    expect(onSend).not.toHaveBeenCalled()
    fireEvent.click(firstAdded)
    expect(onSend.mock.calls).toEqual([[text(MORE[0])]])
    expect(setInput).not.toHaveBeenCalled()
    // The top three do not move: the added cards are out of the flow, and the
    // pressed button keeps its box, so the block above them keeps its height.
    expect(topGrid.querySelectorAll('button')).toHaveLength(3)
    expect(screen.getByTestId('more-ideas')).toHaveClass('absolute')
    expect(screen.getByTestId('more-ideas')).toContainElement(firstAdded)
    expect(screen.getByTestId('show-more-ideas')).toHaveClass('invisible')

    rerender(<WelcomeView setInput={setInput} onSend={onSend} chatKey="chat-b" />)
    expect(cardNames()).toEqual(FIRST_RUN.map(text))
    expect(moreButton()).not.toBeNull()
    // Opened in the second chat too, the first chat's ideas are still open on
    // the way back, and focus is not taken.
    fireEvent.click(moreButton()!)
    act(() => { (document.activeElement as HTMLElement).blur() })
    rerender(<WelcomeView setInput={setInput} onSend={onSend} chatKey="chat-a" />)
    expect(cardNames()).toEqual([...FIRST_RUN, ...MORE].map(text))
    expect(screen.getByRole('button', { name: text(MORE[0]) })).not.toHaveFocus()
  })

  it('turns the cards off while nothing can be sent, so a click never replaces a draft', async () => {
    serve([])
    const setInput = vi.fn()
    renderWithProviders(<WelcomeView setInput={setInput} />)
    const card = await screen.findByRole('button', { name: text(FIRST_RUN[0]) })
    expect(card).toBeDisabled()
    fireEvent.click(card)
    expect(setInput).not.toHaveBeenCalled()
  })

  it('shows each card\'s full text, with no one-line cut', async () => {
    serve([])
    renderWithProviders(<WelcomeView setInput={vi.fn()} onSend={vi.fn()} />)
    const card = await screen.findByRole('button', { name: text(FIRST_RUN[0]) })
    expect(card.innerHTML).not.toMatch(/truncate|line-clamp/)
    expect(card.className).not.toContain(':absolute')
    expect(card.parentElement!.className).toMatch(/:min-h-\[108px\]/)
    expect(card.parentElement!.className).not.toMatch(/:h-\[108px\]/)
  })

  it('decides on Try today before the cards are drawn: a late count replaces no card on screen', async () => {
    serve([])
    const { rerender } = renderWithProviders(<WelcomeView setInput={vi.fn()} chatKey="chat-a" />)
    await screen.findByRole('button', { name: text(FIRST_RUN[2]) })
    tryToday.count = 2
    onTestFinished(() => { tryToday.count = 0 })
    rerender(<WelcomeView setInput={vi.fn()} chatKey="chat-a" />)
    expect(screen.queryByTestId('try-today-entry')).toBeNull()
    expect(cardNames()).toEqual(FIRST_RUN.map(text))
    rerender(<WelcomeView setInput={vi.fn()} chatKey="chat-b" />)
    expect(screen.getByTestId('try-today-entry')).toBeEnabled()
    expect(cardNames()).toEqual(FIRST_RUN.slice(0, 2).map(text))
  })

  it('leaves the card area empty for at most a second, then keeps the cards it drew until the next new chat', () => {
    vi.useFakeTimers()
    onTestFinished(() => { vi.useRealTimers() })
    vi.spyOn(api, 'suggestions').mockReturnValue(new Promise(() => {}))
    const { queryClient, rerender } = renderWithProviders(<WelcomeView setInput={vi.fn()} chatKey="chat-a" />)
    expect(screen.queryAllByRole('button')).toEqual([])
    act(() => { vi.advanceTimersByTime(1000) })
    expect(cardNames()).toEqual(FIRST_RUN.map(text))
    // Crew's suggestions arrive late: the cards on screen stay.
    act(() => { queryClient.setQueryData(['suggestions'], { suggestions: ['zzq one', 'zzq two', 'zzq three'], generated_at: 1, stale: false }) })
    expect(cardNames()).toEqual(FIRST_RUN.map(text))
    rerender(<WelcomeView setInput={vi.fn()} chatKey="chat-b" />)
    expect(cardNames()).toEqual(['zzq one', 'zzq two', 'zzq three'])
  })

  it('a double click on a card sends once', async () => {
    serve([])
    const onSend = vi.fn(() => new Promise(() => {}))
    renderWithProviders(<WelcomeView setInput={vi.fn()} onSend={onSend} />)
    const card = await screen.findByRole('button', { name: text(FIRST_RUN[0]) })
    fireEvent.click(card)
    fireEvent.click(card)
    expect(onSend).toHaveBeenCalledTimes(1)
  })

  it('shows the first three of Crew\'s suggestions and the rest behind the button', async () => {
    serve(['zzq one', 'zzq two', 'zzq three', 'zzq four', 'zzq five'])
    renderWithProviders(<WelcomeView setInput={vi.fn()} />)
    await screen.findByRole('button', { name: 'zzq one' })
    expect(cardNames()).toEqual(['zzq one', 'zzq two', 'zzq three'])
    fireEvent.click(moreButton()!)
    expect(cardNames()).toEqual(['zzq one', 'zzq two', 'zzq three', 'zzq four', 'zzq five'])
  })

  it('a click sends the card\'s text once and leaves the message box alone', async () => {
    serve([])
    const setInput = vi.fn()
    const onSend = vi.fn()
    renderWithProviders(<WelcomeView setInput={setInput} onSend={onSend} />)
    fireEvent.click(await screen.findByRole('button', { name: text(FIRST_RUN[0]) }))
    expect(onSend.mock.calls).toEqual([[text(FIRST_RUN[0])]])
    expect(setInput).not.toHaveBeenCalled()
  })

  it('with the preview off a click still fills the message box', () => {
    localStorage.removeItem(PREVIEW_FIRST_RUN_CARDS)
    serve([])
    const setInput = vi.fn()
    const onSend = vi.fn()
    renderWithProviders(<WelcomeView setInput={setInput} onSend={onSend} />)
    fireEvent.click(screen.getByRole('button', { name: text('suggestion_daily_reminder') }))
    expect(setInput).toHaveBeenCalledWith(text('suggestion_daily_reminder'))
    expect(onSend).not.toHaveBeenCalled()
  })

  it('fills up to three with first-run cards when Crew serves fewer', async () => {
    serve(['zzq only'])
    renderWithProviders(<WelcomeView setInput={vi.fn()} />)
    await screen.findByRole('button', { name: 'zzq only' })
    expect(cardNames()).toEqual(['zzq only', text(FIRST_RUN[0]), text(FIRST_RUN[1])])
  })

  it('a failed suggestions request still shows three cards and the error line', async () => {
    vi.spyOn(api, 'suggestions').mockRejectedValue(new Error('zzq down'))
    renderWithProviders(<WelcomeView setInput={vi.fn()} />)
    expect(await screen.findByRole('alert')).toHaveTextContent(text('suggestions_failed_to_load'))
    expect(cardNames()).toEqual(FIRST_RUN.map(text))
    expect(moreButton()).not.toBeNull()
  })
})
