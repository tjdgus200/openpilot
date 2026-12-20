"""Exercise camerad startup and sensor setup using PC stand-ins for device I/O."""
import subprocess
from pathlib import Path

CAMERAD = Path(__file__).resolve().parents[1]


def test_park_view_hardware_profile(tmp_path):
  main = (CAMERAD / "main.cc").read_text()
  camera = (CAMERAD / "cameras/camera_qcom2.cc").read_text()
  spectra = (CAMERAD / "cameras/spectra.cc").read_text()
  bootstrap = camera[camera.index("void camerad_thread("):camera.index("  // poll events")]
  configure = spectra[spectra.index('  LOG("-- Configuring sensor")'):spectra.index("void SpectraCamera::configISP()")]
  sensor_start = spectra[spectra.index("void SpectraCamera::sensors_start()"):spectra.index("void SpectraCamera::sensors_poke")]
  cli = main[main.index("int main("):].replace("int main(", "int camera_main(", 1)
  harness = r'''
#include <algorithm>
#include <cassert>
#include <cstdint>
#include <cstdlib>
#include <initializer_list>
#include <iostream>
#include <memory>
#include <optional>
#include <string>
#include <string_view>
#include <vector>
#define LOG(...) ((void)0)
#define LOGD(...) ((void)0)
#define CAM_SENSOR_PACKET_OPCODE_SENSOR_CONFIG 1
enum VisionStreamType { VISION_STREAM_WIDE_ROAD, VISION_STREAM_ROAD, VISION_STREAM_DRIVER };
struct CameraConfig { VisionStreamType stream_type; bool enabled; };
CameraConfig ALL_CAMERA_CONFIGS[] = {{VISION_STREAM_WIDE_ROAD,true},{VISION_STREAM_ROAD,true},{VISION_STREAM_DRIVER,true}};
struct i2c_random_wr_payload { uint32_t reg_addr, reg_data; };
#include "sensors/ar0231_registers.h"
#include "sensors/ox03c10_registers.h"
#include "sensors/os04c10_registers.h"
namespace cereal { struct FrameData { enum class ImageSensor { AR0231, OX03C10, OS04C10 }; }; }
using SensorType = cereal::FrameData::ImageSensor;
struct Sensor {
  SensorType image_sensor;
  std::vector<i2c_random_wr_payload> init_reg_array, start_reg_array;
  bool data_word = true;
};
int probed, started, streaming, expected_sync;
SensorType sensor_type;
struct SpectraMaster {
  std::optional<VisionStreamType> park_stream;
  int sync_camera_count = 0;
  void init() {}
  ~SpectraMaster() {assert(sync_camera_count==expected_sync);}
};
struct VisionIpcServer {explicit VisionIpcServer(const char *){} void start_listener(){}};
struct SpectraCamera {
  SpectraMaster *m;
  CameraConfig cc;
  bool enabled;
  std::unique_ptr<Sensor> sensor;
  SpectraCamera(SpectraMaster *master, CameraConfig config): m(master),cc(config),enabled(config.enabled),sensor(new Sensor{}) {}
  void sensors_i2c(const i2c_random_wr_payload *regs, size_t n, int, bool) {
    const auto& start=sensor->start_reg_array.front();
    uint32_t bit=sensor_type==SensorType::AR0231 ? 4 : 1;
    for(size_t i=0;i<n;++i) if(regs[i].reg_addr==start.reg_addr && (regs[i].reg_data & bit)) streaming |= 1<<cc.stream_type;
    if(regs==sensor->start_reg_array.data()) started |= 1<<cc.stream_type;
  }
  void sensors_start();
  bool openSensor() {
    probed |= 1<<cc.stream_type;
    sensor->image_sensor=sensor_type;
#define USE_TABLES(TYPE) sensor->init_reg_array.assign(std::begin(init_array_##TYPE),std::end(init_array_##TYPE)); sensor->start_reg_array.assign(std::begin(start_reg_array_##TYPE),std::end(start_reg_array_##TYPE))
    if(sensor_type==SensorType::AR0231){ USE_TABLES(ar0231); }
    if(sensor_type==SensorType::OX03C10){ USE_TABLES(ox03c10); }
    if(sensor_type==SensorType::OS04C10){ USE_TABLES(os04c10); }
'''
  harness += configure + "};\n" + sensor_start
  harness += r'''
struct CameraState {
  SpectraCamera camera;
  CameraState(SpectraMaster *master, CameraConfig config):camera(master,config){}
  void init(VisionIpcServer *) {camera.openSensor();}
};
namespace util {int set_core_affinity(std::initializer_list<int>){return 0;}}
struct Params {bool getBool(const char *){return true;}};
'''
  harness += bootstrap + "}\n" + cli
  harness += r'''
int main() {
  char name[]="camerad", flag[]="--park-view", road[]="road", wide[]="wide", driver[]="driver", invalid[]="unknown";
  char *args[]={name,flag,wide};
  for(auto type:{SensorType::AR0231,SensorType::OX03C10,SensorType::OS04C10}){
    sensor_type=type;
    for(auto selected:{wide,road,driver}){
      probed=started=streaming=0; expected_sync=1; args[2]=selected;
      assert(camera_main(3,args)==0);
      int index=selected==wide?0:selected==road?1:2;
      assert(started==(1<<index) && streaming==started);
      assert(probed==(selected==driver?7:3));
    }
    probed=started=streaming=0; expected_sync=3;
    assert(camera_main(1,args)==0 && probed==7 && started==7 && streaming==7);
  }
  probed=started=streaming=0; args[2]=invalid;
  assert(camera_main(3,args)!=0 && camera_main(2,args)!=0 && probed==0);
  ALL_CAMERA_CONFIGS[1].enabled=false; expected_sync=0; args[2]=road;
  assert(camera_main(3,args)==0 && started==0 && streaming==0);
}
'''
  source = tmp_path / "park_capture.cc"
  binary = tmp_path / "park_capture"
  source.write_text(harness)
  subprocess.run(["g++", "-std=c++17", "-I", str(CAMERAD), str(source), "-o", str(binary)], check=True)
  subprocess.run([str(binary)], check=True)
