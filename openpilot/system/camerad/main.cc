#include "system/camerad/cameras/camera_common.h"

#include <cassert>
#include <string_view>

#include "common/params.h"
#include "common/util.h"

int main(int argc, char *argv[]) {
  std::optional<VisionStreamType> park_stream;
  if (argc != 1) {
    if (argc != 3 || std::string_view(argv[1]) != "--park-view") return 2;
    const std::string_view lens(argv[2]);
    if (lens == "road") park_stream = VISION_STREAM_ROAD;
    else if (lens == "wide") park_stream = VISION_STREAM_WIDE_ROAD;
    else if (lens == "driver") park_stream = VISION_STREAM_DRIVER;
    else return 2;
  }

  // AGNOS isolates cores6..7. Keep camera work off the general-purpose core5,
  // where background reclaim and planner/radard can delay ready frames.
  // Short FIFO53 control/state work shares core6; card runs on core5.
  // Camera keeps normal priority; onroad UI shares core6 at nice19.
  // Camera IRQ placement in Tici.set_power_save must use the same core.
  int ret = util::set_core_affinity({6});
  assert(ret == 0 || Params().getBool("IsOffroad")); // failure ok while offroad due to offlining cores

  camerad_thread(park_stream);
  return 0;
}
