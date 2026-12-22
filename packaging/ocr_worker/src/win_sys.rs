//! Minimal Win32 FFI for loading local onnxruntime.dll and pinning hybrid CPU P-cores.
//! No network libraries (Winsock/WinHTTP/TLS) are linked anywhere in this binary.

use std::collections::{BTreeMap, HashSet};
use std::ffi::c_void;
use std::os::windows::ffi::OsStrExt;
use std::path::Path;

pub type HModule = *mut c_void;
pub type FarProc = *const c_void;

#[link(name = "kernel32")]
extern "system" {
    fn LoadLibraryW(lp_lib_file_name: *const u16) -> HModule;
    fn GetProcAddress(h_module: HModule, lp_proc_name: *const u8) -> FarProc;
    fn GetCurrentProcess() -> *mut c_void;
    fn GetProcessAffinityMask(
        h_process: *mut c_void,
        lp_process_affinity_mask: *mut usize,
        lp_system_affinity_mask: *mut usize,
    ) -> i32;
}

pub fn to_wide_null(path: &Path) -> Vec<u16> {
    let mut wide: Vec<u16> = path.as_os_str().encode_wide().collect();
    wide.push(0);
    wide
}

pub fn load_library(path: &Path) -> Result<HModule, String> {
    let wide = to_wide_null(path);
    let handle = unsafe { LoadLibraryW(wide.as_ptr()) };
    if handle.is_null() {
        return Err(format!("Failed to load DLL: {}", path.display()));
    }
    Ok(handle)
}

pub fn get_proc_address(module: HModule, symbol_null_terminated: &[u8]) -> Result<FarProc, String> {
    let proc = unsafe { GetProcAddress(module, symbol_null_terminated.as_ptr()) };
    if proc.is_null() {
        return Err(format!(
            "Missing symbol: {}",
            String::from_utf8_lossy(symbol_null_terminated)
        ));
    }
    Ok(proc)
}

/// Select the top efficiency class only on hybrid, single-group Windows machines
/// with at least 4 physical performance cores. Mirrors app/ocr/worker.py `_performance_cpus`.
pub fn performance_cpus(data: &[u8]) -> Vec<(u32, u8)> {
    let mut groups: BTreeMap<u8, Vec<(u32, u8)>> = BTreeMap::new();
    let mut offset = 0usize;
    while offset < data.len() {
        if data.len() - offset < 8 {
            return Vec::new();
        }
        let size = u32::from_le_bytes(data[offset..offset + 4].try_into().unwrap()) as usize;
        let kind = u32::from_le_bytes(data[offset + 4..offset + 8].try_into().unwrap());
        if size < 8 || size > data.len() - offset {
            return Vec::new();
        }
        if kind == 0 {
            if size < 20 {
                return Vec::new();
            }
            let cpu = u32::from_le_bytes(data[offset + 8..offset + 12].try_into().unwrap());
            let group = u16::from_le_bytes(data[offset + 12..offset + 14].try_into().unwrap());
            let core = data[offset + 15];
            let efficiency = data[offset + 18];
            let flags = data[offset + 19];
            if group != 0 || (flags & 2) != 0 {
                return Vec::new();
            }
            groups.entry(efficiency).or_default().push((cpu, core));
        }
        offset += size;
    }
    if groups.len() < 2 {
        return Vec::new();
    }
    let fast = groups.into_values().next_back().unwrap_or_default();
    let cores: HashSet<u8> = fast.iter().map(|&(_, c)| c).collect();
    if cores.len() >= 4 {
        fast
    } else {
        Vec::new()
    }
}

/// Pin this child worker to P-cores on hybrid CPUs when unpinned by the OS,
/// and return the optimal intra-op thread count.
pub fn configure_worker_threads() -> i32 {
    let logical = std::thread::available_parallelism()
        .map(|n| n.get())
        .unwrap_or(1);
    let default_threads = logical.min(4).max(1) as i32;

    unsafe {
        let process = GetCurrentProcess();
        let mut allowed: usize = 0;
        let mut system: usize = 0;
        if GetProcessAffinityMask(process, &mut allowed, &mut system) == 0 || allowed != system {
            return default_threads;
        }
        let kernel_name: Vec<u16> = "kernel32.dll\0".encode_utf16().collect();
        let kernel = LoadLibraryW(kernel_name.as_ptr());
        if kernel.is_null() {
            return default_threads;
        }
        let p_get_default = GetProcAddress(kernel, b"GetProcessDefaultCpuSets\0".as_ptr());
        let p_get_info = GetProcAddress(kernel, b"GetSystemCpuSetInformation\0".as_ptr());
        let p_set_default = GetProcAddress(kernel, b"SetProcessDefaultCpuSets\0".as_ptr());
        if p_get_default.is_null() || p_get_info.is_null() || p_set_default.is_null() {
            return default_threads;
        }
        type FnGetDefault = extern "system" fn(*mut c_void, *mut u32, u32, *mut u32) -> i32;
        type FnGetInfo = extern "system" fn(*mut u8, u32, *mut u32, *mut c_void, u32) -> i32;
        type FnSetDefault = extern "system" fn(*mut c_void, *const u32, u32) -> i32;

        let get_default: FnGetDefault = std::mem::transmute(p_get_default);
        let get_info: FnGetInfo = std::mem::transmute(p_get_info);
        let set_default: FnSetDefault = std::mem::transmute(p_set_default);

        let mut required: u32 = 0;
        if get_default(process, std::ptr::null_mut(), 0, &mut required) == 0 || required != 0 {
            return default_threads;
        }
        let mut size: u32 = 0;
        get_info(std::ptr::null_mut(), 0, &mut size, process, 0);
        if size == 0 || size > 1024 * 1024 {
            return default_threads;
        }
        let mut buf = vec![0u8; size as usize];
        if get_info(buf.as_mut_ptr(), size, &mut size, process, 0) == 0 {
            return default_threads;
        }
        let fast = performance_cpus(&buf[..size as usize]);
        if !fast.is_empty() {
            let ids: Vec<u32> = fast.iter().map(|&(cpu, _)| cpu).collect();
            if set_default(process, ids.as_ptr(), ids.len() as u32) != 0 {
                let cores: HashSet<u8> = fast.iter().map(|&(_, c)| c).collect();
                return (cores.len().min(6).max(1)) as i32;
            }
        }
    }
    default_threads
}

#[cfg(test)]
mod tests {
    use super::*;

    fn cpu_entry(index: u32, core: u8, efficiency: u8, group: u16, flags: u8) -> [u8; 32] {
        let mut buf = [0u8; 32];
        buf[0..4].copy_from_slice(&32u32.to_le_bytes());
        buf[4..8].copy_from_slice(&0u32.to_le_bytes());
        buf[8..12].copy_from_slice(&(256 + index).to_le_bytes());
        buf[12..14].copy_from_slice(&group.to_le_bytes());
        buf[14] = index as u8;
        buf[15] = core;
        buf[18] = efficiency;
        buf[19] = flags;
        buf
    }

    #[test]
    fn performance_cpus_selects_hybrid_p_cores_and_rejects_unsafe_topologies() {
        let mut fast = Vec::new();
        for i in 0..8u32 {
            fast.extend_from_slice(&cpu_entry(i, (i / 2) as u8, 1, 0, 0));
        }
        let mut slow = Vec::new();
        for i in 8..12u32 {
            slow.extend_from_slice(&cpu_entry(i, i as u8, 0, 0, 0));
        }
        let mut hybrid = fast.clone();
        hybrid.extend_from_slice(&slow);
        let expected: Vec<(u32, u8)> = (0..8u32).map(|i| (256 + i, (i / 2) as u8)).collect();
        assert_eq!(performance_cpus(&hybrid), expected);
        assert!(performance_cpus(&fast).is_empty());

        let mut too_few = fast[..4 * 32].to_vec();
        too_few.extend_from_slice(&slow);
        assert!(performance_cpus(&too_few).is_empty());

        let mut multi_group = hybrid.clone();
        multi_group.extend_from_slice(&cpu_entry(13, 13, 1, 1, 0));
        assert!(performance_cpus(&multi_group).is_empty());

        let mut reserved = hybrid.clone();
        reserved.extend_from_slice(&cpu_entry(13, 13, 1, 0, 2));
        assert!(performance_cpus(&reserved).is_empty());

        let mut truncated = hybrid.clone();
        truncated.extend_from_slice(&[0u8; 32]);
        assert!(performance_cpus(&truncated).is_empty());
    }
}
