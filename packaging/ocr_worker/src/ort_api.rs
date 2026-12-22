//! Direct zero-dependency C API bindings to pinned onnxruntime.dll (CPU-only).
//! Vtable slot indices verified against microsoft/onnxruntime v1.23.2 onnxruntime_c_api.h.

use std::ffi::{c_char, c_int, c_void, CStr, CString};
use std::path::Path;
use std::ptr;

use crate::win_sys::{get_proc_address, load_library, to_wide_null};

pub const PINNED_ORT_VERSION: &str = "1.23.2";
const ORT_API_VERSION: u32 = 23;
const ORT_LOGGING_LEVEL_FATAL: c_int = 4;
const ORT_ENABLE_ALL: c_int = 99;
const ONNX_TENSOR_ELEMENT_DATA_TYPE_FLOAT: c_int = 1;
const ORT_ARENA_ALLOCATOR: c_int = 1;
const ORT_MEM_TYPE_DEFAULT: c_int = 0;

// Verified slot indices inside struct OrtApi (v1.23.2, 390 total pointers, ABI-stable prefix):
const IDX_GET_ERROR_MESSAGE: usize = 2;
const IDX_CREATE_ENV: usize = 3;
const IDX_CREATE_SESSION: usize = 7;
const IDX_RUN: usize = 9;
const IDX_CREATE_SESSION_OPTIONS: usize = 10;
const IDX_ENABLE_MEM_PATTERN: usize = 16;
const IDX_ENABLE_CPU_MEM_ARENA: usize = 18;
const IDX_SET_SESSION_LOG_SEVERITY_LEVEL: usize = 22;
const IDX_SET_SESSION_GRAPH_OPT_LEVEL: usize = 23;
const IDX_SET_INTRA_OP_NUM_THREADS: usize = 24;
const IDX_SET_INTER_OP_NUM_THREADS: usize = 25;
const IDX_SESSION_GET_INPUT_NAME: usize = 36;
const IDX_SESSION_GET_OUTPUT_NAME: usize = 37;
const IDX_CREATE_TENSOR_WITH_DATA: usize = 49;
const IDX_GET_TENSOR_MUTABLE_DATA: usize = 51;
const IDX_GET_DIMENSIONS_COUNT: usize = 61;
const IDX_GET_DIMENSIONS: usize = 62;
const IDX_GET_TENSOR_TYPE_AND_SHAPE: usize = 65;
const IDX_CREATE_CPU_MEMORY_INFO: usize = 69;
const IDX_ALLOCATOR_FREE: usize = 76;
const IDX_GET_ALLOCATOR_DEFAULT: usize = 78;
const IDX_RELEASE_ENV: usize = 92;
const IDX_RELEASE_STATUS: usize = 93;
const IDX_RELEASE_MEMORY_INFO: usize = 94;
const IDX_RELEASE_SESSION: usize = 95;
const IDX_RELEASE_VALUE: usize = 96;
const IDX_RELEASE_TENSOR_TYPE_AND_SHAPE_INFO: usize = 99;
const IDX_RELEASE_SESSION_OPTIONS: usize = 100;
const IDX_SESSION_GET_MODEL_METADATA: usize = 111;
const IDX_METADATA_LOOKUP_CUSTOM_MAP: usize = 116;
const IDX_RELEASE_MODEL_METADATA: usize = 118;
const IDX_ADD_SESSION_CONFIG_ENTRY: usize = 130;
const IDX_APPEND_EXECUTION_PROVIDER: usize = 216;

#[repr(C)]
struct OrtApiBase {
    get_api: extern "system" fn(version: u32) -> *const usize,
    get_version_string: extern "system" fn() -> *const c_char,
}

#[derive(Clone, Copy)]
pub struct OrtApiTable {
    ptrs: *const usize,
}

unsafe impl Send for OrtApiTable {}
unsafe impl Sync for OrtApiTable {}

impl OrtApiTable {
    #[inline]
    unsafe fn slot<F: Copy>(&self, index: usize) -> F {
        let p = *self.ptrs.add(index);
        std::mem::transmute_copy::<usize, F>(&p)
    }

    unsafe fn check(&self, status: *mut c_void) -> Result<(), String> {
        if status.is_null() {
            return Ok(());
        }
        let get_msg: extern "system" fn(*const c_void) -> *const c_char =
            self.slot(IDX_GET_ERROR_MESSAGE);
        let release: extern "system" fn(*mut c_void) = self.slot(IDX_RELEASE_STATUS);
        let msg = CStr::from_ptr(get_msg(status))
            .to_string_lossy()
            .into_owned();
        release(status);
        Err(msg)
    }
}

pub struct OrtRuntime {
    pub api: OrtApiTable,
    env: *mut c_void,
    mem_info: *mut c_void,
    allocator: *mut c_void,
}

unsafe impl Send for OrtRuntime {}
unsafe impl Sync for OrtRuntime {}

impl OrtRuntime {
    pub fn load(dll_path: &Path) -> Result<Self, String> {
        let module = load_library(dll_path)?;
        let base_fn_ptr = get_proc_address(module, b"OrtGetApiBase\0")?;
        let get_base: extern "system" fn() -> *const OrtApiBase =
            unsafe { std::mem::transmute(base_fn_ptr) };
        let base = unsafe { &*get_base() };
        let ver = unsafe { CStr::from_ptr((base.get_version_string)()) }
            .to_string_lossy()
            .into_owned();
        if ver != PINNED_ORT_VERSION {
            return Err(format!(
                "Unsupported ONNX Runtime version: {} (expected {})",
                ver, PINNED_ORT_VERSION
            ));
        }
        let api_ptrs = (base.get_api)(ORT_API_VERSION);
        if api_ptrs.is_null() {
            return Err("Failed to acquire ORT API v23".into());
        }
        let api = OrtApiTable { ptrs: api_ptrs };

        let mut env: *mut c_void = ptr::null_mut();
        let logid = CString::new("zhixu_ocr").unwrap();
        unsafe {
            let create_env: extern "system" fn(c_int, *const c_char, *mut *mut c_void) -> *mut c_void =
                api.slot(IDX_CREATE_ENV);
            api.check(create_env(ORT_LOGGING_LEVEL_FATAL, logid.as_ptr(), &mut env))?;
        }

        let mut mem_info: *mut c_void = ptr::null_mut();
        unsafe {
            let create_mem: extern "system" fn(c_int, c_int, *mut *mut c_void) -> *mut c_void =
                api.slot(IDX_CREATE_CPU_MEMORY_INFO);
            api.check(create_mem(ORT_ARENA_ALLOCATOR, ORT_MEM_TYPE_DEFAULT, &mut mem_info))?;
        }

        let mut allocator: *mut c_void = ptr::null_mut();
        unsafe {
            let get_alloc: extern "system" fn(*mut *mut c_void) -> *mut c_void =
                api.slot(IDX_GET_ALLOCATOR_DEFAULT);
            api.check(get_alloc(&mut allocator))?;
        }

        Ok(Self {
            api,
            env,
            mem_info,
            allocator,
        })
    }

    pub fn load_session(&self, model_path: &Path, intra_threads: i32) -> Result<OrtSession, String> {
        let mut opts: *mut c_void = ptr::null_mut();
        unsafe {
            let create_opts: extern "system" fn(*mut *mut c_void) -> *mut c_void =
                self.api.slot(IDX_CREATE_SESSION_OPTIONS);
            self.api.check(create_opts(&mut opts))?;
        }

        let setup_res = (|| -> Result<*mut c_void, String> {
            unsafe {
                let set_log: extern "system" fn(*mut c_void, c_int) -> *mut c_void =
                    self.api.slot(IDX_SET_SESSION_LOG_SEVERITY_LEVEL);
                let set_opt: extern "system" fn(*mut c_void, c_int) -> *mut c_void =
                    self.api.slot(IDX_SET_SESSION_GRAPH_OPT_LEVEL);
                let set_intra: extern "system" fn(*mut c_void, c_int) -> *mut c_void =
                    self.api.slot(IDX_SET_INTRA_OP_NUM_THREADS);
                let set_inter: extern "system" fn(*mut c_void, c_int) -> *mut c_void =
                    self.api.slot(IDX_SET_INTER_OP_NUM_THREADS);
                let enable_arena: extern "system" fn(*mut c_void) -> *mut c_void =
                    self.api.slot(IDX_ENABLE_CPU_MEM_ARENA);
                let enable_mem: extern "system" fn(*mut c_void) -> *mut c_void =
                    self.api.slot(IDX_ENABLE_MEM_PATTERN);
                let add_cfg: extern "system" fn(
                    *mut c_void,
                    *const c_char,
                    *const c_char,
                ) -> *mut c_void = self.api.slot(IDX_ADD_SESSION_CONFIG_ENTRY);

                self.api.check(set_log(opts, ORT_LOGGING_LEVEL_FATAL))?;
                self.api.check(set_opt(opts, ORT_ENABLE_ALL))?;
                self.api.check(set_intra(opts, intra_threads))?;
                self.api.check(set_inter(opts, 1))?;
                self.api.check(enable_arena(opts))?;
                self.api.check(enable_mem(opts))?;

                let k_intra = CString::new("session.intra_op.allow_spinning").unwrap();
                let k_inter = CString::new("session.inter_op.allow_spinning").unwrap();
                let v_zero = CString::new("0").unwrap();
                self.api.check(add_cfg(opts, k_intra.as_ptr(), v_zero.as_ptr()))?;
                self.api.check(add_cfg(opts, k_inter.as_ptr(), v_zero.as_ptr()))?;

                // Configure strictly CPU execution with kSameAsRequested arena growth.
                let append_ep: extern "system" fn(
                    *mut c_void,
                    *const c_char,
                    *const *const c_char,
                    *const *const c_char,
                    usize,
                ) -> *mut c_void = self.api.slot(IDX_APPEND_EXECUTION_PROVIDER);
                let ep_name = CString::new("CPU").unwrap();
                let k_arena = CString::new("arena_extend_strategy").unwrap();
                let v_arena = CString::new("kSameAsRequested").unwrap();
                let keys = [k_arena.as_ptr()];
                let vals = [v_arena.as_ptr()];
                // Ignore if generic CPU provider option is unsupported; CPU EP is always default.
                let st = append_ep(opts, ep_name.as_ptr(), keys.as_ptr(), vals.as_ptr(), 1);
                if !st.is_null() {
                    let release_st: extern "system" fn(*mut c_void) =
                        self.api.slot(IDX_RELEASE_STATUS);
                    release_st(st);
                }

                let wide_path = to_wide_null(model_path);
                let create_sess: extern "system" fn(
                    *const c_void,
                    *const u16,
                    *const c_void,
                    *mut *mut c_void,
                ) -> *mut c_void = self.api.slot(IDX_CREATE_SESSION);
                let mut sess: *mut c_void = ptr::null_mut();
                self.api
                    .check(create_sess(self.env, wide_path.as_ptr(), opts, &mut sess))?;
                Ok(sess)
            }
        })();

        unsafe {
            let release_opts: extern "system" fn(*mut c_void) =
                self.api.slot(IDX_RELEASE_SESSION_OPTIONS);
            release_opts(opts);
        }

        let session = setup_res?;
        let input_name = self.get_io_name(session, IDX_SESSION_GET_INPUT_NAME)?;
        let output_name = self.get_io_name(session, IDX_SESSION_GET_OUTPUT_NAME)?;

        Ok(OrtSession {
            api: self.api,
            mem_info: self.mem_info,
            allocator: self.allocator,
            session,
            input_name,
            output_name,
        })
    }

    fn get_io_name(&self, session: *mut c_void, slot_idx: usize) -> Result<CString, String> {
        unsafe {
            let get_name: extern "system" fn(
                *const c_void,
                usize,
                *mut c_void,
                *mut *mut c_char,
            ) -> *mut c_void = self.api.slot(slot_idx);
            let alloc_free: extern "system" fn(*mut c_void, *mut c_void) -> *mut c_void =
                self.api.slot(IDX_ALLOCATOR_FREE);
            let mut raw: *mut c_char = ptr::null_mut();
            self.api.check(get_name(session, 0, self.allocator, &mut raw))?;
            let s = CStr::from_ptr(raw).to_owned();
            let _ = self.api.check(alloc_free(self.allocator, raw as *mut c_void));
            Ok(s)
        }
    }
}

impl Drop for OrtRuntime {
    fn drop(&mut self) {
        unsafe {
            if !self.mem_info.is_null() {
                let release_mem: extern "system" fn(*mut c_void) =
                    self.api.slot(IDX_RELEASE_MEMORY_INFO);
                release_mem(self.mem_info);
            }
            if !self.env.is_null() {
                let release_env: extern "system" fn(*mut c_void) = self.api.slot(IDX_RELEASE_ENV);
                release_env(self.env);
            }
        }
    }
}

pub struct OrtSession {
    api: OrtApiTable,
    mem_info: *mut c_void,
    allocator: *mut c_void,
    session: *mut c_void,
    input_name: CString,
    output_name: CString,
}

unsafe impl Send for OrtSession {}
unsafe impl Sync for OrtSession {}

impl OrtSession {
    pub fn custom_metadata(&self, key: &str) -> Result<Option<String>, String> {
        let ckey = CString::new(key).map_err(|e| e.to_string())?;
        unsafe {
            let get_meta: extern "system" fn(*const c_void, *mut *mut c_void) -> *mut c_void =
                self.api.slot(IDX_SESSION_GET_MODEL_METADATA);
            let lookup: extern "system" fn(
                *const c_void,
                *mut c_void,
                *const c_char,
                *mut *mut c_char,
            ) -> *mut c_void = self.api.slot(IDX_METADATA_LOOKUP_CUSTOM_MAP);
            let release_meta: extern "system" fn(*mut c_void) =
                self.api.slot(IDX_RELEASE_MODEL_METADATA);
            let alloc_free: extern "system" fn(*mut c_void, *mut c_void) -> *mut c_void =
                self.api.slot(IDX_ALLOCATOR_FREE);

            let mut meta: *mut c_void = ptr::null_mut();
            self.api.check(get_meta(self.session, &mut meta))?;
            let mut val_ptr: *mut c_char = ptr::null_mut();
            let res = self
                .api
                .check(lookup(meta, self.allocator, ckey.as_ptr(), &mut val_ptr));
            release_meta(meta);
            res?;
            if val_ptr.is_null() {
                return Ok(None);
            }
            let text = CStr::from_ptr(val_ptr).to_string_lossy().into_owned();
            let _ = self
                .api
                .check(alloc_free(self.allocator, val_ptr as *mut c_void));
            Ok(Some(text))
        }
    }

    pub fn run_f32(&self, input: &[f32], shape: &[i64]) -> Result<(Vec<f32>, Vec<i64>), String> {
        unsafe {
            let create_tensor: extern "system" fn(
                *const c_void,
                *mut c_void,
                usize,
                *const i64,
                usize,
                c_int,
                *mut *mut c_void,
            ) -> *mut c_void = self.api.slot(IDX_CREATE_TENSOR_WITH_DATA);
            let run_fn: extern "system" fn(
                *mut c_void,
                *const c_void,
                *const *const c_char,
                *const *const c_void,
                usize,
                *const *const c_char,
                usize,
                *mut *mut c_void,
            ) -> *mut c_void = self.api.slot(IDX_RUN);
            let release_val: extern "system" fn(*mut c_void) = self.api.slot(IDX_RELEASE_VALUE);

            let mut in_val: *mut c_void = ptr::null_mut();
            self.api.check(create_tensor(
                self.mem_info,
                input.as_ptr() as *mut c_void,
                std::mem::size_of_val(input),
                shape.as_ptr(),
                shape.len(),
                ONNX_TENSOR_ELEMENT_DATA_TYPE_FLOAT,
                &mut in_val,
            ))?;

            let in_names = [self.input_name.as_ptr()];
            let out_names = [self.output_name.as_ptr()];
            let in_vals = [in_val as *const c_void];
            let mut out_val: *mut c_void = ptr::null_mut();

            let run_res = self.api.check(run_fn(
                self.session,
                ptr::null(),
                in_names.as_ptr(),
                in_vals.as_ptr(),
                1,
                out_names.as_ptr(),
                1,
                &mut out_val,
            ));
            release_val(in_val);
            run_res?;

            let extract_res = (|| -> Result<(Vec<f32>, Vec<i64>), String> {
                let get_shape_info: extern "system" fn(
                    *const c_void,
                    *mut *mut c_void,
                ) -> *mut c_void = self.api.slot(IDX_GET_TENSOR_TYPE_AND_SHAPE);
                let get_dim_count: extern "system" fn(*const c_void, *mut usize) -> *mut c_void =
                    self.api.slot(IDX_GET_DIMENSIONS_COUNT);
                let get_dims: extern "system" fn(*const c_void, *mut i64, usize) -> *mut c_void =
                    self.api.slot(IDX_GET_DIMENSIONS);
                let release_shape_info: extern "system" fn(*mut c_void) =
                    self.api.slot(IDX_RELEASE_TENSOR_TYPE_AND_SHAPE_INFO);
                let get_data: extern "system" fn(*mut c_void, *mut *mut c_void) -> *mut c_void =
                    self.api.slot(IDX_GET_TENSOR_MUTABLE_DATA);

                let mut info: *mut c_void = ptr::null_mut();
                self.api.check(get_shape_info(out_val, &mut info))?;
                let mut ndims: usize = 0;
                let dim_res = self.api.check(get_dim_count(info, &mut ndims));
                if let Err(e) = dim_res {
                    release_shape_info(info);
                    return Err(e);
                }
                let mut dims = vec![0i64; ndims];
                let d_res = self.api.check(get_dims(info, dims.as_mut_ptr(), ndims));
                release_shape_info(info);
                d_res?;

                let mut total: usize = 1;
                for &d in &dims {
                    if d < 0 {
                        return Err("Negative output dimension".into());
                    }
                    total = total
                        .checked_mul(d as usize)
                        .ok_or_else(|| "Output tensor size overflow".to_string())?;
                }
                let mut data_ptr: *mut c_void = ptr::null_mut();
                self.api.check(get_data(out_val, &mut data_ptr))?;
                let slice = std::slice::from_raw_parts(data_ptr as *const f32, total);
                Ok((slice.to_vec(), dims))
            })();

            release_val(out_val);
            extract_res
        }
    }
}

impl Drop for OrtSession {
    fn drop(&mut self) {
        unsafe {
            if !self.session.is_null() {
                let release: extern "system" fn(*mut c_void) = self.api.slot(IDX_RELEASE_SESSION);
                release(self.session);
            }
        }
    }
}
