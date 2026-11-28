import { useCallback, useState } from 'react'
import { Link } from 'react-router'
import { financeApi } from '../../api/finance'
import type { CategoryTotal, Expense, SpendingSummary } from '../../api/types'
import { Card } from '../../components/ui/Card'
import { Icon } from '../../components/ui/Icon'
import { PageState } from '../../components/ui/PageState'
import { StatCard } from '../../components/ui/StatCard'
import { monthOf, monthRange, shiftMonth, todayIso } from '../../lib/dates'
import { categoryLabel, formatDayMonth, formatMoney, formatMonth, ratio } from '../../lib/format'
import { useApi } from '../../lib/useApi'

export function FinancePage() {
  const [thisMonth] = useState(() => monthOf(todayIso()))
  const [month, setMonth] = useState(thisMonth)

  return (
    <div className="flex flex-col gap-6 px-10 pt-8 pb-12 max-sm:px-4">
      <header className="flex flex-wrap items-center justify-between gap-4">
        <div className="flex flex-col gap-1.5">
          <h1 className="m-0 font-display text-[32px] font-semibold tracking-tight">Finance</h1>
          <div className="flex items-center gap-1 text-sm text-muted">
            <button
              type="button"
              onClick={() => setMonth((m) => shiftMonth(m, -1))}
              aria-label="Previous month"
              className="flex size-8 cursor-pointer items-center justify-center rounded-lg border-none bg-transparent text-muted hover:bg-bubble hover:text-ink"
            >
              <Icon name="chevronLeft" size={16} />
            </button>
            <span aria-live="polite" className="min-w-32 text-center font-medium text-ink">
              {formatMonth(month)}
            </span>
            <button
              type="button"
              onClick={() => setMonth((m) => shiftMonth(m, 1))}
              disabled={month >= thisMonth}
              aria-label="Next month"
              className="flex size-8 cursor-pointer items-center justify-center rounded-lg border-none bg-transparent text-muted hover:bg-bubble hover:text-ink disabled:cursor-not-allowed disabled:opacity-30"
            >
              <Icon name="chevronRight" size={16} />
            </button>
          </div>
        </div>
        <Link
          to="/assistant"
          className="flex h-11 items-center gap-2 rounded-xl bg-accent px-4.5 text-sm font-semibold text-on-accent no-underline hover:bg-accent-hover"
        >
          <Icon name="newChat" size={16} />
          Add with chat
        </Link>
      </header>

      {/* key: a new month mounts a fresh loader, so an old month's data never flashes up. */}
      <MonthData key={month} month={month} />
    </div>
  )
}

function MonthData({ month }: { month: string }) {
  const load = useCallback(() => {
    const { from, to } = monthRange(month)
    return financeApi.summary(from, to)
  }, [month])
  const state = useApi(load)
  return <PageState state={state}>{(data) => <Month data={data} />}</PageState>
}

function Month({ data }: { data: SpendingSummary }) {
  if (data.transactions_total === 0) {
    return (
      <div className="flex flex-col items-center gap-3 rounded-2xl border border-dashed border-line px-6 py-14 text-center">
        <p className="m-0 text-lg font-semibold">No expenses in {formatMonth(monthOf(data.start))}</p>
        <p className="m-0 max-w-md text-sm text-muted">
          Tell LifePilot something like “Spent 250 on lunch at Cafe Madras”. It saves the expense, checks it against
          the database, and it shows up here.
        </p>
        <Link to="/assistant" className="text-sm font-semibold text-accent hover:text-accent-hover">
          Open the assistant
        </Link>
      </div>
    )
  }

  const top = data.by_category[0]
  return (
    <>
      <section aria-label="Month summary" className="grid grid-cols-[repeat(auto-fit,minmax(200px,1fr))] gap-4">
        <StatCard
          label="Spent"
          value={formatMoney(data.spent, data.currency)}
          hint={data.other_currencies.length > 0 ? `+ ${otherCurrencies(data)}` : undefined}
        />
        <StatCard label="Expenses" value={data.transactions_total} hint={data.count === data.transactions_total ? undefined : `${data.count} in ${data.currency}`} />
        <StatCard
          label="Top category"
          value={top ? categoryLabel(top.category) : '—'}
          hint={top && `${formatMoney(top.amount, data.currency)} · ${top.count} expense${top.count === 1 ? '' : 's'}`}
        />
      </section>

      <div className="flex flex-wrap items-start gap-5">
        <Card title="Spending by category" className="min-w-0 flex-[2_1_380px]">
          {data.by_category.length > 0 ? (
            <CategoryBars categories={data.by_category} currency={data.currency} />
          ) : (
            <p className="m-0 text-sm text-muted">No spending in {data.currency} this month.</p>
          )}
        </Card>
        <Card title="Coming next" className="min-w-0 flex-[1_1_240px] gap-2">
          <p className="m-0 text-sm text-muted">
            Budgets, income and money lent or borrowed arrive with the Finance phase. Until then this page shows only
            real expenses: nothing here is sample data.
          </p>
        </Card>
      </div>

      <Card
        title="Expenses"
        action={
          <span className="text-sm text-muted">
            {data.transactions.length < data.transactions_total
              ? `Latest ${data.transactions.length} of ${data.transactions_total}`
              : `${data.transactions_total} this month`}
          </span>
        }
        className="gap-3"
      >
        <ExpenseTable expenses={data.transactions} />
      </Card>
    </>
  )
}

function otherCurrencies(data: SpendingSummary): string {
  return data.other_currencies.map((c) => formatMoney(c.total, c.currency)).join(' + ')
}

function CategoryBars({ categories, currency }: { categories: CategoryTotal[]; currency: string }) {
  // Bars are relative to the largest category (the first: the server sorts by amount).
  const largest = categories[0]?.amount ?? '0'
  return (
    <ul className="m-0 grid list-none grid-cols-[112px_minmax(0,1fr)_96px] items-center gap-x-3 gap-y-3.5 p-0 text-sm">
      {categories.map((c) => (
        <li key={c.category} className="contents">
          <span className="truncate font-medium">{categoryLabel(c.category)}</span>
          <div aria-hidden="true" className="h-3 rounded bg-line-soft">
            <div className="h-3 rounded bg-accent" style={{ width: `${ratio(c.amount, largest) * 100}%` }} />
          </div>
          <span className="text-right tabular-nums">{formatMoney(c.amount, currency)}</span>
        </li>
      ))}
    </ul>
  )
}

const SOURCE_LABEL: Record<Expense['source'], string> = { chat: 'Chat', manual: 'Manual', import: 'Import' }

function ExpenseTable({ expenses }: { expenses: Expense[] }) {
  const cell = 'border-b border-line-soft px-2 py-3'
  const head = 'border-b border-line px-2 py-2.5 text-xs font-semibold tracking-wide text-muted uppercase'
  return (
    <div className="overflow-x-auto">
      <table className="w-full min-w-[620px] border-collapse text-left text-sm">
        <thead>
          <tr>
            <th scope="col" className={head}>Date</th>
            <th scope="col" className={head}>Description</th>
            <th scope="col" className={head}>Category</th>
            <th scope="col" className={head}>Added via</th>
            <th scope="col" className={`${head} text-right`}>Amount</th>
          </tr>
        </thead>
        <tbody>
          {expenses.map((e) => (
            <tr key={e.id} className="[&:last-child>td]:border-b-0">
              <td className={`${cell} text-muted`}>{formatDayMonth(e.spent_on)}</td>
              <td className={`${cell} font-medium`}>
                {[e.merchant, e.description].filter(Boolean).join(' · ') || <span className="text-muted">—</span>}
              </td>
              <td className={cell}>{categoryLabel(e.category)}</td>
              <td className={`${cell} text-muted`}>{SOURCE_LABEL[e.source]}</td>
              <td className={`${cell} text-right font-medium tabular-nums`}>{formatMoney(e.amount, e.currency)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}
