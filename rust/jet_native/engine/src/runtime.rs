//! Direct ONNX Runtime C API, loaded at runtime. Linux, little endian only.
//! No Python interpreter, Python callbacks or Python objects in an inference session.
use crate::{Bank, Result};
use libloading::Library;
use ort_sys::*;
use std::ffi::{CStr, CString};
use std::os::unix::ffi::OsStrExt;
use std::path::Path;
use std::ptr::{null, null_mut};

pub struct Runtime {
    _lib: Library,
    api: *const OrtApi,
    env: *mut OrtEnv,
    opts: *mut OrtSessionOptions,
    session: *mut OrtSession,
    info: *mut OrtMemoryInfo,
    trt: *mut OrtTensorRTProviderOptionsV2,
    cuda: *mut OrtCUDAProviderOptionsV2,
}

impl Drop for Runtime {
    fn drop(&mut self) {
        unsafe {
            let api = &*self.api;
            if !self.session.is_null() {
                (api.ReleaseSession)(self.session);
            }
            if !self.info.is_null() {
                (api.ReleaseMemoryInfo)(self.info);
            }
            if !self.opts.is_null() {
                (api.ReleaseSessionOptions)(self.opts);
            }
            if !self.trt.is_null() {
                (api.ReleaseTensorRTProviderOptions)(self.trt);
            }
            if !self.cuda.is_null() {
                (api.ReleaseCUDAProviderOptions)(self.cuda);
            }
            if !self.env.is_null() {
                (api.ReleaseEnv)(self.env);
            }
        }
    }
}

unsafe fn check(api: &OrtApi, status: OrtStatusPtr) -> Result<()> {
    if status.0.is_null() {
        return Ok(());
    }
    let reason = CStr::from_ptr((api.GetErrorMessage)(status.0))
        .to_string_lossy()
        .into_owned();
    (api.ReleaseStatus)(status.0);
    Err(reason)
}

struct Values<'a> {
    api: &'a OrtApi,
    ptrs: Vec<*mut OrtValue>,
}
impl Drop for Values<'_> {
    fn drop(&mut self) {
        for &p in &self.ptrs {
            if !p.is_null() {
                unsafe { (self.api.ReleaseValue)(p) }
            }
        }
    }
}
impl Runtime {
    /// Load only a deployment-owned library. No PATH or library search is used.
    pub(crate) fn open(so: &Path, model: &Path, gpu: bool) -> Result<Self> {
        if !so.is_absolute() {
            return Err("absolute runtime path required".into());
        }
        let filename = CString::new(model.as_os_str().as_bytes()).map_err(|e| e.to_string())?;
        unsafe {
            let lib = Library::new(so).map_err(|e| e.to_string())?;
            let get = lib
                .get::<unsafe extern "system" fn() -> *const OrtApiBase>(b"OrtGetApiBase\0")
                .map_err(|e| e.to_string())?;
            let base = get().as_ref().ok_or("missing API base")?;
            let api = (base.GetApi)(ORT_API_VERSION)
                .as_ref()
                .ok_or("ABI mismatch")?;
            let mut this = Self {
                _lib: lib,
                api,
                env: null_mut(),
                opts: null_mut(),
                session: null_mut(),
                info: null_mut(),
                trt: null_mut(),
                cuda: null_mut(),
            };
            check(
                api,
                (api.CreateEnv)(
                    OrtLoggingLevel::ORT_LOGGING_LEVEL_ERROR,
                    c"jet-native".as_ptr(),
                    &mut this.env,
                ),
            )?;
            check(api, (api.DisableTelemetryEvents)(this.env))?;
            check(api, (api.CreateSessionOptions)(&mut this.opts))?;
            check(api, (api.SetIntraOpNumThreads)(this.opts, 1))?;
            check(api, (api.SetInterOpNumThreads)(this.opts, 1))?;
            check(
                api,
                (api.SetSessionExecutionMode)(this.opts, ExecutionMode::ORT_SEQUENTIAL),
            )?;
            check(
                api,
                (api.SetSessionGraphOptimizationLevel)(
                    this.opts,
                    GraphOptimizationLevel::ORT_DISABLE_ALL,
                ),
            )?;
            if gpu {
                // A missing provider must not start an unqualified CPU-only service.
                check(
                    api,
                    (api.AddSessionConfigEntry)(
                        this.opts,
                        c"session.disable_cpu_ep_fallback".as_ptr(),
                        c"1".as_ptr(),
                    ),
                )?;
                check(api, (api.CreateTensorRTProviderOptions)(&mut this.trt))?;
                let keys = [c"trt_fp16_enable".as_ptr()];
                let values = [c"1".as_ptr()];
                check(
                    api,
                    (api.UpdateTensorRTProviderOptions)(
                        this.trt,
                        keys.as_ptr(),
                        values.as_ptr(),
                        keys.len(),
                    ),
                )?;
                check(
                    api,
                    (api.SessionOptionsAppendExecutionProvider_TensorRT_V2)(this.opts, this.trt),
                )?;
                check(api, (api.CreateCUDAProviderOptions)(&mut this.cuda))?;
                check(
                    api,
                    (api.SessionOptionsAppendExecutionProvider_CUDA_V2)(this.opts, this.cuda),
                )?;
            }
            check(
                api,
                (api.CreateSession)(this.env, filename.as_ptr(), this.opts, &mut this.session),
            )?;
            check(
                api,
                (api.CreateCpuMemoryInfo)(
                    OrtAllocatorType::OrtArenaAllocator,
                    OrtMemType::OrtMemTypeDefault,
                    &mut this.info,
                ),
            )?;
            Ok(this)
        }
    }

    pub(crate) fn execute(&mut self, inputs: &mut Bank, outputs: &mut Bank) -> Result<()> {
        unsafe {
            let api = &*self.api;
            let mut values = Values {
                api,
                ptrs: Vec::with_capacity(inputs.len() + outputs.len()),
            };
            let mut names = Vec::with_capacity(values.ptrs.capacity());
            // Keep both banks exclusively borrowed until synchronous Run returns. The C
            // tensor wrappers borrow the allocations, and are released before swapping state.
            let ni = inputs.len();
            for (name, t) in inputs.iter_mut().chain(outputs.iter_mut()) {
                names.push(name.as_ptr());
                let ty = if t.half {
                    ONNXTensorElementDataType::ONNX_TENSOR_ELEMENT_DATA_TYPE_FLOAT16
                } else {
                    ONNXTensorElementDataType::ONNX_TENSOR_ELEMENT_DATA_TYPE_FLOAT
                };
                let mut v = null_mut();
                check(
                    api,
                    (api.CreateTensorWithDataAsOrtValue)(
                        self.info,
                        t.words.as_mut_ptr().cast(),
                        t.bytes,
                        t.shape.as_ptr(),
                        t.shape.len(),
                        ty,
                        &mut v,
                    ),
                )?;
                values.ptrs.push(v);
            }
            let (iv, ov) = values.ptrs.split_at_mut(ni);
            check(
                api,
                (api.Run)(
                    self.session,
                    null(),
                    names.as_ptr(),
                    iv.as_ptr().cast(),
                    ni,
                    names[ni..].as_ptr(),
                    ov.len(),
                    ov.as_mut_ptr(),
                ),
            )
        }
    }
}
