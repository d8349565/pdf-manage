//! WebView2 child of a Qt-owned HWND. All entry points and callbacks run on
//! that window's STA. The owner queues callbacks before opening Qt dialogs.
use std::{
    cell::{Cell, RefCell},
    collections::HashMap,
    ffi::{c_char, c_void, CStr, CString},
    ptr::null_mut,
    rc::Rc,
    sync::atomic::{AtomicUsize, Ordering},
};
use webview2_com::{Microsoft::Web::WebView2::Win32::*, *};
use windows::{
    core::{Error, Interface, Result, HSTRING, PCWSTR, PWSTR},
    Win32::{
        Foundation::{E_POINTER, HWND, RECT},
        System::{
            Com::{CoInitializeEx, CoUninitialize, COINIT_APARTMENTTHREADED},
            Threading::GetCurrentThreadId,
        },
        UI::WindowsAndMessaging::{GetClientRect, GetWindowThreadProcessId, IsWindow},
    },
};

type Callback = extern "C" fn(usize, *const c_char);
type Handle = *mut c_void;

struct View {
    parent: HWND,
    token: usize,
    callback: Callback,
    controller: RefCell<Option<ICoreWebView2Controller>>,
    bounds: Cell<RECT>,
    failed: Cell<bool>,
}

// Pass opaque IDs rather than widget addresses through COM. Late events and
// stale calls cannot target a new editor reusing the old window or allocation.
static NEXT_ID: AtomicUsize = AtomicUsize::new(1);
thread_local! {
    static VIEWS: RefCell<HashMap<usize, Rc<View>>> = RefCell::new(HashMap::new());
}

fn find(id: usize) -> Option<Rc<View>> {
    let view = VIEWS.try_with(|v| v.borrow().get(&id).cloned()).ok()??;
    (!view.failed.get() && unsafe { IsWindow(Some(view.parent)).as_bool() }).then_some(view)
}

impl View {
    fn send(&self, text: String) {
        if let Ok(message) = CString::new(text) {
            (self.callback)(self.token, message.as_ptr());
        }
    }
}

fn fatal(id: usize, stage: &str, code: i32) {
    if let Some(view) = find(id) {
        view.failed.set(true);
        // Only static stage labels and numeric HRESULTs, never user text.
        view.send(format!(
            r#"{{"event":"fatal","message":"WebView2 {stage} (0x{code:08X})"}}"#
        ));
    }
}

// WebMessageAsJson cannot start with a raw record separator. Only paths
// resolved by WebView2 from OS file objects can enter this callback channel.
// The document receives file display names, never paths supplied by the host.
unsafe fn file_drop(args: &ICoreWebView2WebMessageReceivedEventArgs) -> Result<String> {
    let objects = args
        .cast::<ICoreWebView2WebMessageReceivedEventArgs2>()?
        .AdditionalObjects()?;
    let mut count = 0;
    objects.Count(&mut count)?;
    let mut message = String::from("\x1ePDF");
    for i in 0..count {
        let file = objects.GetValueAtIndex(i)?.cast::<ICoreWebView2File>()?;
        let mut path = PWSTR::null();
        file.Path(&mut path)?;
        let path = take_pwstr(path);
        if path.is_empty()
            || path.chars().any(char::is_control)
            || message.len() + path.len() >= 2_000_000
        {
            return Ok(String::from("\x1ePDF"));
        }
        message.push('\n');
        message.push_str(&path);
    }
    Ok(message)
}

unsafe fn configure(
    id: usize,
    controller: &ICoreWebView2Controller,
    env: &ICoreWebView2Environment,
) -> Result<()> {
    let web = controller.CoreWebView2()?;
    let settings = web.Settings()?.cast::<ICoreWebView2Settings4>()?;
    settings.SetIsWebMessageEnabled(true)?;
    settings.SetAreHostObjectsAllowed(false)?;
    settings.SetAreDefaultScriptDialogsEnabled(false)?;
    settings.SetAreDefaultContextMenusEnabled(false)?;
    settings.SetAreDevToolsEnabled(false)?;
    settings.SetAreBrowserAcceleratorKeysEnabled(false)?;
    settings.SetIsStatusBarEnabled(false)?;
    settings.SetIsZoomControlEnabled(false)?;
    settings.SetIsBuiltInErrorPageEnabled(false)?;
    settings.SetIsPasswordAutosaveEnabled(false)?;
    settings.SetIsGeneralAutofillEnabled(false)?;
    controller
        .cast::<ICoreWebView2Controller4>()?
        .SetAllowExternalDrop(true)?;

    // Registrations live exactly as long as this controller. None retains the
    // controller or the Python callback. Close releases the event handlers.
    let mut token = 0;
    let mut initial = true;
    web.add_NavigationStarting(
        &NavigationStartingEventHandler::create(Box::new(move |_, args| {
            if let Some(args) = args {
                let mut uri = PWSTR::null();
                // NavigateToString reports the inline HTML as a data URI on
                // current runtimes. Its message source is still about:blank.
                // Consume this allowance exactly once, before any page script.
                let allowed = initial && args.Uri(&mut uri).is_ok() && {
                    let address = take_pwstr(uri);
                    address == "about:blank"
                        || address.starts_with("data:text/html;charset=utf-8;base64,")
                };
                initial = false;
                if !allowed {
                    args.SetCancel(true)?;
                }
            }
            Ok(())
        })),
        &mut token,
    )?;
    web.add_FrameNavigationStarting(
        &NavigationStartingEventHandler::create(Box::new(|_, args| {
            if let Some(args) = args {
                args.SetCancel(true)?;
            }
            Ok(())
        })),
        &mut token,
    )?;
    web.add_NewWindowRequested(
        &NewWindowRequestedEventHandler::create(Box::new(|_, args| {
            if let Some(args) = args {
                args.SetHandled(true)?;
            }
            Ok(())
        })),
        &mut token,
    )?;
    web.add_PermissionRequested(
        &PermissionRequestedEventHandler::create(Box::new(|_, args| {
            if let Some(args) = args {
                args.SetState(COREWEBVIEW2_PERMISSION_STATE_DENY)?;
            }
            Ok(())
        })),
        &mut token,
    )?;
    let modern = web.cast::<ICoreWebView2_18>()?;
    modern.add_DownloadStarting(
        &DownloadStartingEventHandler::create(Box::new(|_, args| {
            if let Some(args) = args {
                args.SetCancel(true)?;
                args.SetHandled(true)?;
            }
            Ok(())
        })),
        &mut token,
    )?;
    modern.add_LaunchingExternalUriScheme(
        &LaunchingExternalUriSchemeEventHandler::create(Box::new(|_, args| {
            if let Some(args) = args {
                args.SetCancel(true)?;
            }
            Ok(())
        })),
        &mut token,
    )?;
    // The packaged document has its own hash-based CSP. No server or file URLs
    // are required for the editor. Refuse all requests for external resources.
    for url in ["http://*", "https://*", "file://*"] {
        web.AddWebResourceRequestedFilter(
            &HSTRING::from(url),
            COREWEBVIEW2_WEB_RESOURCE_CONTEXT_ALL,
        )?;
    }
    let environment = env.clone();
    web.add_WebResourceRequested(
        &WebResourceRequestedEventHandler::create(Box::new(move |_, args| {
            if let Some(args) = args {
                let deny = environment.CreateWebResourceResponse(
                    None,
                    403,
                    windows::core::w!("Forbidden"),
                    PCWSTR::null(),
                )?;
                args.SetResponse(&deny)?;
            }
            Ok(())
        })),
        &mut token,
    )?;
    web.add_WebMessageReceived(
        &WebMessageReceivedEventHandler::create(Box::new(move |_, args| {
            if let Some(args) = args {
                let mut source = PWSTR::null();
                args.Source(&mut source)?;
                if take_pwstr(source) == "about:blank" {
                    let mut json = PWSTR::null();
                    args.WebMessageAsJson(&mut json)?;
                    let message = take_pwstr(json);
                    if let Some(view) = find(id) {
                        if message == r#""pdf-drop""# {
                            view.send(file_drop(&args).unwrap_or_else(|_| String::from("\x1ePDF")));
                        } else {
                            view.send(message);
                        }
                    }
                }
            }
            Ok(())
        })),
        &mut token,
    )?;
    web.add_ProcessFailed(
        &ProcessFailedEventHandler::create(Box::new(move |_, args| {
            if let Some(args) = args {
                let mut kind = COREWEBVIEW2_PROCESS_FAILED_KIND_BROWSER_PROCESS_EXITED;
                args.ProcessFailedKind(&mut kind)?;
                if kind == COREWEBVIEW2_PROCESS_FAILED_KIND_BROWSER_PROCESS_EXITED
                    || kind == COREWEBVIEW2_PROCESS_FAILED_KIND_RENDER_PROCESS_EXITED
                {
                    fatal(id, "process", kind.0);
                }
            }
            Ok(())
        })),
        &mut token,
    )?;
    Ok(())
}

unsafe fn start_controller(id: usize, env: ICoreWebView2Environment, html: HSTRING) -> Result<()> {
    let Some(view) = find(id) else { return Ok(()) };
    let environment = env.clone();
    let ready = CreateCoreWebView2ControllerCompletedHandler::create(Box::new(
        move |result, controller| {
            let Some(view) = find(id) else {
                if let Some(controller) = controller {
                    let _ = controller.Close();
                }
                return Ok(());
            };
            let setup = result.and_then(|_| {
                let controller = controller.ok_or_else(|| Error::from(E_POINTER))?;
                view.controller.replace(Some(controller.clone()));
                configure(id, &controller, &environment)?;
                controller.SetBounds(view.bounds.get())?;
                controller.SetIsVisible(true)?;
                controller.CoreWebView2()?.NavigateToString(&html)
            });
            if let Err(err) = setup {
                fatal(id, "controller", err.code().0);
            }
            Ok(())
        },
    ));
    env.CreateCoreWebView2Controller(view.parent, &ready)
}

/// # Safety
/// Strings must be valid NUL-terminated UTF-8, HTML must come from the trusted
/// application bundle, and callback must remain callable until zx_destroy.
#[no_mangle]
pub unsafe extern "C" fn zx_create(
    parent: usize,
    data_folder_utf8: *const c_char,
    html_utf8: *const c_char,
    callback: Option<Callback>,
    token: usize,
) -> Handle {
    let parent = HWND(parent as *mut c_void);
    let Some(callback) = callback else {
        return null_mut();
    };
    if data_folder_utf8.is_null()
        || html_utf8.is_null()
        || GetWindowThreadProcessId(parent, None) != GetCurrentThreadId()
    {
        return null_mut();
    }
    let (Ok(folder), Ok(html)) = (
        CStr::from_ptr(data_folder_utf8).to_str(),
        CStr::from_ptr(html_utf8).to_str(),
    ) else {
        return null_mut();
    };
    let mut bounds = RECT::default();
    if folder.is_empty()
        || html.is_empty()
        || GetClientRect(parent, &mut bounds).is_err()
        || CoInitializeEx(None, COINIT_APARTMENTTHREADED).is_err()
    {
        return null_mut();
    }
    let id = NEXT_ID.fetch_add(1, Ordering::Relaxed);
    let view = Rc::new(View {
        parent,
        token,
        callback,
        controller: RefCell::new(None),
        bounds: Cell::new(bounds),
        failed: Cell::new(false),
    });
    VIEWS.with(|views| views.borrow_mut().insert(id, view));
    let html = HSTRING::from(html);
    let ready =
        CreateCoreWebView2EnvironmentCompletedHandler::create(Box::new(move |result, env| {
            let setup = result.and_then(|_| {
                start_controller(id, env.ok_or_else(|| Error::from(E_POINTER))?, html)
            });
            if let Err(err) = setup {
                fatal(id, "environment", err.code().0);
            }
            Ok(())
        }));
    if CreateCoreWebView2EnvironmentWithOptions(
        PCWSTR::null(),
        &HSTRING::from(folder),
        None,
        &ready,
    )
    .is_err()
    {
        zx_destroy(id as Handle);
        return null_mut();
    }
    id as Handle
}

#[no_mangle]
pub extern "C" fn zx_resize(handle: Handle, width: i32, height: i32) {
    if let Some(view) = find(handle as usize) {
        let bounds = RECT {
            left: 0,
            top: 0,
            right: width.max(0),
            bottom: height.max(0),
        };
        view.bounds.set(bounds);
        let controller = view.controller.borrow().clone();
        if let Some(c) = controller {
            unsafe {
                let _ = c.SetBounds(bounds);
            }
        }
    }
}

/// # Safety
/// json_utf8 must point to a NUL-terminated UTF-8 JSON string for this call.
#[no_mangle]
pub unsafe extern "C" fn zx_post(handle: Handle, json_utf8: *const c_char) {
    if json_utf8.is_null() {
        return;
    }
    if let (Some(view), Ok(message)) = (find(handle as usize), CStr::from_ptr(json_utf8).to_str()) {
        let controller = view.controller.borrow().clone();
        if let Some(c) = controller {
            if let Err(err) = c
                .CoreWebView2()
                .and_then(|web| web.PostWebMessageAsJson(&HSTRING::from(message)))
            {
                fatal(handle as usize, "post", err.code().0);
            }
        }
    }
}

#[no_mangle]
pub extern "C" fn zx_focus(handle: Handle) {
    if let Some(view) = find(handle as usize) {
        let controller = view.controller.borrow().clone();
        if let Some(c) = controller {
            unsafe {
                let _ = c.MoveFocus(COREWEBVIEW2_MOVE_FOCUS_REASON_PROGRAMMATIC);
            }
        }
    }
}

#[no_mangle]
pub extern "C" fn zx_destroy(handle: Handle) {
    let removed = VIEWS.with(|views| views.borrow_mut().remove(&(handle as usize)));
    if let Some(view) = removed {
        if let Some(controller) = view.controller.take() {
            unsafe {
                let _ = controller.Close();
            }
        }
        unsafe {
            CoUninitialize();
        }
    }
}
