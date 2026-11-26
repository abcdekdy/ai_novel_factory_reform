import { useEffect, useState } from 'react'
import { motion, AnimatePresence } from 'framer-motion'
import { useStore } from './stores/useStore'
import { useSSE } from './stores/useSSE'
import Sidebar from './components/Sidebar'
import CreateTab from './pages/CreateTab'
import WorkspaceTab from './pages/WorkspaceTab'
import PreviewTab from './pages/PreviewTab'
import ProjectsTab from './pages/ProjectsTab'
import SettingsTab from './pages/SettingsTab'
import WorldViewReviewDialog from './components/WorldViewReviewDialog'
import OutlineReviewDialog from './components/OutlineReviewDialog'
import ContinuationReviewDialog from './components/ContinuationReviewDialog'
import LaunchScreen from './components/LaunchScreen'
import { AlertCircle, X, Bell, BookOpen, PenTool } from 'lucide-react'

const TAB_COMPONENTS = [CreateTab, WorkspaceTab, PreviewTab, ProjectsTab, SettingsTab]

export default function App() {
  const activeTab = useStore((s) => s.activeTab)
  const setActiveTab = useStore((s) => s.setActiveTab)
  const isRunning = useStore((s) => s.isRunning)
  const pendingWorldView = useStore((s) => s.pendingWorldView)
  const pendingOutline = useStore((s) => s.pendingOutline)
  const pendingContinuationOutline = useStore((s) => s.pendingContinuationOutline)
  const reviewDismissed = useStore((s) => s.reviewDismissed)
  const setPendingWorldView = useStore((s) => s.setPendingWorldView)
  const setPendingOutline = useStore((s) => s.setPendingOutline)
  const setPendingContinuationOutline = useStore((s) => s.setPendingContinuationOutline)
  const dismissReview = useStore((s) => s.dismissReview)
  const showReview = useStore((s) => s.showReview)
  const error = useStore((s) => s.error)
  const setError = useStore((s) => s.setError)
  const [launched, setLaunched] = useState(false)

  // 启动 SSE 连接（连接建立后会回填一次流水线状态）
  useSSE()

  // 刷新或重连时若后端已有运行中/待审阅任务，自动跳过启动页进入工作台
  useEffect(() => {
    if (!launched && (isRunning || pendingWorldView || pendingOutline || pendingContinuationOutline)) {
      setLaunched(true)
      setActiveTab(1)
    }
  }, [launched, isRunning, pendingWorldView, pendingOutline, pendingContinuationOutline, setActiveTab])

  if (!launched) {
    return <LaunchScreen onLaunch={() => setLaunched(true)} />
  }

  const ActiveComponent = TAB_COMPONENTS[activeTab]

  // 同一时间只展示优先级最高的一个审阅对话框，避免遮罩叠加和 ESC 冲突
  const activeReviewModal: 'world' | 'outline' | 'continuation' | null =
    pendingWorldView && !reviewDismissed.world
      ? 'world'
      : pendingOutline && !reviewDismissed.outline
        ? 'outline'
        : pendingContinuationOutline && !reviewDismissed.continuation
          ? 'continuation'
          : null

  return (
    <div className="flex h-full w-full overflow-hidden bg-apple-bg">
      {/* 侧边栏 */}
      <Sidebar />

      {/* 主内容区 */}
      <main className="flex-1 overflow-hidden relative">
        <motion.div
          key={activeTab}
          initial={{ opacity: 0, y: 12 }}
          animate={{ opacity: 1, y: 0 }}
          transition={{ duration: 0.2, ease: [0.25, 0.46, 0.45, 0.94] }}
          className="h-full w-full"
        >
          <ActiveComponent />
        </motion.div>
      </main>

      {/* 顶部悬浮通知堆叠容器（居中于主内容区，避免错误提示与审阅横幅互相遮挡） */}
      <div className="fixed top-4 left-16 right-0 z-[100] flex flex-col items-center gap-2 px-4 pointer-events-none">
        <AnimatePresence>
          {error && (
            <motion.div
              key="global-error"
              initial={{ opacity: 0, y: -16 }}
              animate={{ opacity: 1, y: 0 }}
              exit={{ opacity: 0, y: -16 }}
              className="pointer-events-auto flex items-center gap-3 px-5 py-3 rounded-apple-lg bg-apple-error text-white shadow-apple-lg max-w-md w-fit"
            >
              <AlertCircle size={18} className="shrink-0" />
              <span className="text-sm flex-1 select-text">{error}</span>
              <button
                onClick={() => setError(null)}
                aria-label="关闭错误提示"
                className="shrink-0 opacity-70 hover:opacity-100"
              >
                <X size={16} />
              </button>
            </motion.div>
          )}

          {pendingWorldView && reviewDismissed.world && (
            <motion.button
              key="review-world-banner"
              initial={{ opacity: 0, y: -16 }}
              animate={{ opacity: 1, y: 0 }}
              exit={{ opacity: 0, y: -16 }}
              className="pointer-events-auto flex items-center gap-3 px-5 py-3 rounded-apple-lg bg-apple-blue text-white shadow-apple-lg max-w-md w-fit"
              onClick={() => showReview('world')}
            >
              <motion.div
                animate={{ scale: [1, 1.2, 1] }}
                transition={{ duration: 1.5, repeat: Infinity }}
              >
                <Bell size={18} />
              </motion.div>
              <span className="text-sm flex-1">世界观待审阅，点击继续</span>
              <BookOpen size={16} />
            </motion.button>
          )}

          {pendingOutline && reviewDismissed.outline && (
            <motion.button
              key="review-outline-banner"
              initial={{ opacity: 0, y: -16 }}
              animate={{ opacity: 1, y: 0 }}
              exit={{ opacity: 0, y: -16 }}
              className="pointer-events-auto flex items-center gap-3 px-5 py-3 rounded-apple-lg bg-apple-success text-white shadow-apple-lg max-w-md w-fit"
              onClick={() => showReview('outline')}
            >
              <motion.div
                animate={{ scale: [1, 1.2, 1] }}
                transition={{ duration: 1.5, repeat: Infinity }}
              >
                <Bell size={18} />
              </motion.div>
              <span className="text-sm flex-1">详细大纲待审阅，点击继续</span>
              <PenTool size={16} />
            </motion.button>
          )}

          {pendingContinuationOutline && reviewDismissed.continuation && (
            <motion.button
              key="review-continuation-banner"
              initial={{ opacity: 0, y: -16 }}
              animate={{ opacity: 1, y: 0 }}
              exit={{ opacity: 0, y: -16 }}
              className="pointer-events-auto flex items-center gap-3 px-5 py-3 rounded-apple-lg bg-apple-success text-white shadow-apple-lg max-w-md w-fit"
              onClick={() => showReview('continuation')}
            >
              <motion.div
                animate={{ scale: [1, 1.2, 1] }}
                transition={{ duration: 1.5, repeat: Infinity }}
              >
                <Bell size={18} />
              </motion.div>
              <span className="text-sm flex-1">续写大纲待审阅，点击继续</span>
              <PenTool size={16} />
            </motion.button>
          )}
        </AnimatePresence>
      </div>

      {/* 审阅对话框：互斥渲染，关闭 = 暂时收起，可从横幅/工作台重新打开 */}
      {activeReviewModal === 'world' && pendingWorldView && (
        <WorldViewReviewDialog
          worldView={pendingWorldView}
          onClose={() => dismissReview('world')}
          onConfirmed={() => setPendingWorldView(null)}
        />
      )}
      {activeReviewModal === 'outline' && pendingOutline && (
        <OutlineReviewDialog
          outline={pendingOutline}
          onClose={() => dismissReview('outline')}
          onConfirmed={() => setPendingOutline(null)}
        />
      )}
      {activeReviewModal === 'continuation' && pendingContinuationOutline && (
        <ContinuationReviewDialog
          outline={pendingContinuationOutline}
          onClose={() => dismissReview('continuation')}
          onConfirmed={() => setPendingContinuationOutline(null)}
        />
      )}
    </div>
  )
}
