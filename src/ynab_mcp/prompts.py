from .server import mcp


@mcp.prompt()
def daily_review() -> str:
    """今日の支出を振り返るための定型プロンプト。"""
    return (
        'get_period_summary(period="daily") を使って今日の支出実績を取得し、'
        "月次予算からの按分ペース(参考値)と比較して、使いすぎているカテゴリがないか教えてください。"
        "気になるカテゴリがあれば list_transactions で明細も確認してください。"
    )


@mcp.prompt()
def weekly_review() -> str:
    """今週の支出を振り返るための定型プロンプト。"""
    return (
        'get_period_summary(period="weekly") を使って今週の支出実績を取得し、'
        "月次予算からの按分ペース(参考値)と比較してこのペースで月末まで問題ないか教えてください。"
        "予算オーバーが心配なカテゴリがあれば具体的な取引を list_transactions で確認してください。"
    )


@mcp.prompt()
def monthly_review() -> str:
    """今月の支出を振り返るための定型プロンプト。"""
    return (
        'get_period_summary(period="monthly") と get_categories を使って'
        "今月のカテゴリ別の予算消化状況を確認し、予算超過・予算に余裕があるカテゴリを整理してください。"
        "来月の予算調整の参考になる示唆があれば教えてください。"
    )
