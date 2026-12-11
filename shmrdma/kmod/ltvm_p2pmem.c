// SPDX-License-Identifier: GPL-2.0
/*
 * ltvm_p2pmem: an ivshmem BAR as PCI peer-to-peer DMA memory.
 *
 * ltvm's --p2pmem gives a VM QEMU's ivshmem-plain device, whose BAR 2 is
 * a host memfd.  This driver registers that BAR with the kernel's P2PDMA
 * core and publishes it, so a process can mmap P2P memory from
 * /sys/bus/pci/devices/<bdf>/p2pmem/allocate, as from an NVMe CMB.
 *
 * The memfd is fd-backed RAM, so QEMU passes it to vhost-user backends
 * with the guest's RAM: shmrdmad can DMA to and from it, which an
 * emulated BAR (the NVMe CMB) does not allow.
 */
#include <linux/module.h>
#include <linux/pci.h>
#include <linux/pci-p2pdma.h>

#define IVSHMEM_SHMEM_BAR	2

static int p2pmem_probe(struct pci_dev *pdev, const struct pci_device_id *id)
{
	int rc;

	rc = pcim_enable_device(pdev);
	if (rc)
		return rc;

	rc = pci_p2pdma_add_resource(pdev, IVSHMEM_SHMEM_BAR, 0, 0);
	if (rc) {
		pci_err(pdev, "cannot add BAR %d as P2P memory: %d\n",
			IVSHMEM_SHMEM_BAR, rc);
		return rc;
	}
	pci_p2pmem_publish(pdev, true);
	pci_info(pdev, "published %llu MiB of P2P memory\n",
		 (unsigned long long)pci_resource_len(pdev, IVSHMEM_SHMEM_BAR)
		 >> 20);
	return 0;
}

static void p2pmem_remove(struct pci_dev *pdev)
{
	pci_p2pmem_publish(pdev, false);
}

static const struct pci_device_id p2pmem_ids[] = {
	{ PCI_DEVICE(PCI_VENDOR_ID_REDHAT_QUMRANET, 0x1110) },	/* ivshmem */
	{ }
};
MODULE_DEVICE_TABLE(pci, p2pmem_ids);

static struct pci_driver p2pmem_driver = {
	.name		= "ltvm_p2pmem",
	.id_table	= p2pmem_ids,
	.probe		= p2pmem_probe,
	.remove		= p2pmem_remove,
};
module_pci_driver(p2pmem_driver);

MODULE_DESCRIPTION("ivshmem BAR as PCI P2PDMA memory, for ltvm VMs");
MODULE_LICENSE("GPL");
