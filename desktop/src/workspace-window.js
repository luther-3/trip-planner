function createWorkspaceOpener({ getStatus, isAllowedNavigation, createWindow }) {
  let workspaceWindow = null
  let openingPromise = null

  function failure(reason) {
    return { opened: false, reason }
  }

  function closeFailedWindow(window) {
    if (workspaceWindow === window) workspaceWindow = null
    try {
      if (!window.isDestroyed()) window.close()
    } catch {
      // Keep the safe failure result even if Electron's window teardown throws.
    }
  }

  function open() {
    const status = getStatus()
    if (!status || status.phase !== 'ready') return Promise.resolve(failure('backend_not_ready'))

    if (workspaceWindow && !workspaceWindow.isDestroyed()) {
      if (openingPromise) {
        return openingPromise.then((result) => (
          result.opened ? { ...result, reused: true } : result
        ))
      }
      workspaceWindow.show()
      workspaceWindow.focus()
      return Promise.resolve({ opened: true, reused: true })
    }

    const origin = status.origin
    if (!isAllowedNavigation(origin, origin)) return Promise.resolve(failure('invalid_origin'))

    let window
    try {
      window = createWindow(origin)
    } catch {
      return Promise.resolve(failure('window_create_failed'))
    }

    workspaceWindow = window
    let thisOpeningPromise
    let hasShown = false
    const showWindowIfCurrent = () => {
      if (workspaceWindow !== window || window.isDestroyed() || hasShown) return
      hasShown = true
      window.show()
    }
    window.once('ready-to-show', () => {
      showWindowIfCurrent()
    })
    window.once('closed', () => {
      if (workspaceWindow === window) {
        workspaceWindow = null
        if (openingPromise === thisOpeningPromise) openingPromise = null
      }
    })

    thisOpeningPromise = Promise.resolve()
      .then(() => window.loadURL(origin))
      .then(
        () => {
          if (workspaceWindow !== window || window.isDestroyed()) return failure('window_closed')
          try {
            showWindowIfCurrent()
            window.focus()
            return { opened: true, reused: false }
          } catch {
            closeFailedWindow(window)
            return failure('window_show_failed')
          }
        },
        () => {
          closeFailedWindow(window)
          return failure('load_failed')
        },
      )
      .catch(() => {
        closeFailedWindow(window)
        return failure('load_failed')
      })
      .then((result) => {
        if (openingPromise === thisOpeningPromise) openingPromise = null
        return result
      })
    openingPromise = thisOpeningPromise
    return thisOpeningPromise
  }

  return Object.freeze({ open })
}

module.exports = { createWorkspaceOpener }
